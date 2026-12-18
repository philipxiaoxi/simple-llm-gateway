"""AI 助手内置 Docker 会话沙箱管理器。

设计要点：
1. 纯 httpx 直连 Docker Engine REST API（支持 http://docker-proxy:2375 与 unix:///var/run/docker.sock），
   零额外第三方依赖、无需在 gateway 容器内安装 docker CLI；
2. 零宿主机目录挂载 + 100% 兼容 ReadonlyRootfs + tmpfs：
   Docker Engine 的 PUT/GET /containers/{id}/archive 会被 ReadonlyRootfs 拒绝且无法读写 tmpfs，
   因此工作区初始化、附件/Skills 同步与文件导出全部在容器挂载命名空间内通过标准 Docker Exec API
   完成（仅写 /workspace tmpfs，根文件系统全程保持只读）；
3. 强隔离与资源配额：ReadonlyRootfs、非 root UID 1000、CapDrop ALL、no-new-privileges、
   纯内存 tmpfs（/workspace + /tmp）、默认断网（NetworkMode: none）、内存/CPU/PID/超时上限、
   AutoRemove 与启动孤儿容器清理。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import mimetypes
import posixpath
import secrets
import struct
import tarfile
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.assistant.attachments import (
    ATTACHMENT_TTL,
    attachment_file_path,
    attachment_payload,
    list_conversation_attachments,
    resolve_attachment_local_path,
)
from app.clock import utcnow
from app.config import get_settings
from app.models import AssistantAttachment, Skill
from app.services import external_mcp_artifacts as ext_files
from app.services.skills import list_skill_files, read_skill_file

SANDBOX_LABEL_KEY = "xapi.sandbox"
SANDBOX_LABEL_VALUE = "1"
SANDBOX_WORKSPACE = "/workspace"
SANDBOX_DEFAULT_WORKDIR = "/workspace/work"
MAX_CAPTURED_STREAM_BYTES = 192 * 1024  # 192 KiB per stream
MAX_SYNC_ATTACHMENT_BYTES = 100 * 1024 * 1024  # 100 MiB per synced input file
MAX_SYNC_SKILL_BYTES = 10 * 1024 * 1024  # 10 MiB total per skill sync
# Linux 单个环境变量硬上限 MAX_ARG_STRLEN = 128 KiB，总 ARG_MAX 通常 2 MiB；
# 每条环境变量 60 KiB × 每次最多 8 条 = 480 KiB base64，在所有内核栈配置下都绝对安全。
_ENV_CHUNK_CHARS = 60 * 1024
_ENV_CHUNKS_PER_EXEC = 8

_EXTRACT_INLINE_PY = """
import base64, io, os, posixpath, sys, tarfile
parts = []
i = 0
while True:
    val = os.environ.get(f"XAPI_B64_{i}")
    if val is None:
        break
    parts.append(val)
    i += 1
raw = base64.b64decode("".join(parts))
root = "/workspace"
with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
    for m in tf.getmembers():
        rel = posixpath.normpath(m.name.lstrip("/"))
        if not rel or rel == "." or rel.startswith("..") or "/../" in rel:
            continue
        dest = posixpath.join(root, rel)
        if m.isdir():
            os.makedirs(dest, exist_ok=True)
        elif m.isfile():
            os.makedirs(posixpath.dirname(dest), exist_ok=True)
            if os.path.exists(dest):
                try:
                    os.chmod(dest, 0o644)
                except OSError:
                    pass
            src = tf.extractfile(m)
            if src is not None:
                with open(dest, "wb") as out:
                    out.write(src.read())
                try:
                    os.chmod(dest, m.mode & 0o777)
                except OSError:
                    pass
""".strip()

_APPEND_CHUNK_PY = """
import base64, os, sys
target, mode = sys.argv[1], sys.argv[2]
parts = []
i = 0
while True:
    val = os.environ.get(f"XAPI_B64_{i}")
    if val is None:
        break
    parts.append(val)
    i += 1
with open(target, mode) as out:
    out.write(base64.b64decode("".join(parts)))
""".strip()

_EXTRACT_FILE_PY = """
import os, posixpath, sys, tarfile
archive_path = sys.argv[1]
root = "/workspace"
try:
    with tarfile.open(archive_path, mode="r:gz") as tf:
        for m in tf.getmembers():
            rel = posixpath.normpath(m.name.lstrip("/"))
            if not rel or rel == "." or rel.startswith("..") or "/../" in rel:
                continue
            dest = posixpath.join(root, rel)
            if m.isdir():
                os.makedirs(dest, exist_ok=True)
            elif m.isfile():
                os.makedirs(posixpath.dirname(dest), exist_ok=True)
                if os.path.exists(dest):
                    try:
                        os.chmod(dest, 0o644)
                    except OSError:
                        pass
                src = tf.extractfile(m)
                if src is not None:
                    with open(dest, "wb") as out:
                        out.write(src.read())
                    try:
                        os.chmod(dest, m.mode & 0o777)
                    except OSError:
                        pass
finally:
    try:
        os.unlink(archive_path)
    except OSError:
        pass
""".strip()

_EXPORT_FILE_PY = """
import os, sys
p = sys.argv[1]
lim = int(sys.argv[2])
if not os.path.lexists(p):
    sys.stderr.write("ERR:NOT_FOUND")
    sys.exit(2)
if os.path.islink(p):
    sys.stderr.write("ERR:SYMLINK")
    sys.exit(3)
if os.path.isdir(p):
    sys.stderr.write("ERR:IS_DIR")
    sys.exit(4)
if not os.path.isfile(p):
    sys.stderr.write("ERR:NOT_FILE")
    sys.exit(5)
sz = os.path.getsize(p)
if sz <= 0:
    sys.stderr.write("ERR:EMPTY")
    sys.exit(6)
if sz > lim:
    sys.stderr.write(f"ERR:TOO_LARGE:{sz}")
    sys.exit(7)
with open(p, "rb") as f:
    while True:
        chunk = f.read(65536)
        if not chunk:
            break
        sys.stdout.buffer.write(chunk)
sys.stdout.buffer.flush()
""".strip()

_LIST_WORKSPACE_PY = """
import json, os, posixpath, sys
dirs = sys.argv[1:] or ["outputs", "work", "inputs", "skills"]
items = []
for d in dirs:
    base = posixpath.join("/workspace", d)
    if not os.path.isdir(base):
        continue
    for root, subdirs, files in os.walk(base):
        subdirs[:] = sorted(s for s in subdirs if not s.startswith("."))
        for name in sorted(files):
            if name.startswith(".") or (d == "inputs" and name == "_manifest.json"):
                continue
            full = posixpath.join(root, name)
            if os.path.islink(full):
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = posixpath.relpath(full, "/workspace")
            items.append({
                "path": full,
                "rel": rel,
                "dir": d,
                "name": name,
                "size_bytes": int(st.st_size),
                "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
            })
            if len(items) >= 200:
                break
        if len(items) >= 200:
            break
    if len(items) >= 200:
        break
sys.stdout.write(json.dumps(items, ensure_ascii=False))
""".strip()

MAX_AUTO_STAGE_PER_EXEC = 6
MIN_SANDBOX_TTL_SECONDS = 60
MAX_SANDBOX_TTL_SECONDS = 24 * 3600

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


class SandboxError(RuntimeError):
    """沙箱运行或配置错误（直接面向工具返回，不暴露底层堆栈）。"""


@dataclass
class SandboxSession:
    conversation_id: str
    admin_id: int
    container_id: str
    container_name: str
    allow_network: bool
    created_at: float
    last_used_at: float
    ttl_seconds: int = 900
    expires_at: float = 0.0
    created_at_wall: float = field(default_factory=time.time)
    synced_attachments: dict[str, str] = field(default_factory=dict)  # attachment_id -> /workspace/inputs/...
    synced_skills: set[str] = field(default_factory=set)
    exported_output_signatures: dict[str, tuple[int, int]] = field(default_factory=dict)  # path -> (size, mtime_ns)


def normalize_sandbox_path(raw: str, *, default: str = SANDBOX_DEFAULT_WORKDIR) -> str:
    """规范化容器内路径，严格限定在 /workspace 下，防止越权路径穿越。"""
    text = (raw or "").strip()
    if not text:
        return default
    if not text.startswith("/"):
        text = posixpath.join(SANDBOX_DEFAULT_WORKDIR, text)
    normalized = posixpath.normpath(text)
    if normalized == SANDBOX_WORKSPACE or normalized.startswith(SANDBOX_WORKSPACE + "/"):
        return normalized
    raise SandboxError(f"路径必须位于 {SANDBOX_WORKSPACE} 目录内：{raw}")


def demux_docker_stream_bytes(
    data: bytes,
    *,
    max_stdout_bytes: int = MAX_CAPTURED_STREAM_BYTES,
    max_stderr_bytes: int = MAX_CAPTURED_STREAM_BYTES,
) -> tuple[bytes, bytes, bool]:
    """解析 Docker non-TTY multiplexed stream，分离原始 stdout/stderr 字节。"""
    if not data:
        return b"", b"", False
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    truncated = False
    pos = 0
    total = len(data)
    parsed_any = False

    while pos + 8 <= total:
        stream_type = data[pos]
        pad = data[pos + 1 : pos + 4]
        if stream_type not in (0, 1, 2) or pad != b"\x00\x00\x00":
            if not parsed_any:
                return data[:max_stdout_bytes], b"", len(data) > max_stdout_bytes
            break
        frame_len = struct.unpack(">I", data[pos + 4 : pos + 8])[0]
        pos += 8
        if frame_len == 0:
            parsed_any = True
            continue
        frame_end = min(total, pos + frame_len)
        chunk = data[pos:frame_end]
        pos = frame_end
        parsed_any = True

        if stream_type == 2:
            target = stderr_buf
            limit = max_stderr_bytes
        else:
            target = stdout_buf
            limit = max_stdout_bytes
        remaining = limit - len(target)
        if remaining > 0:
            target.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        else:
            truncated = True

    return bytes(stdout_buf), bytes(stderr_buf), truncated


def demux_docker_stream(data: bytes, *, max_bytes: int = MAX_CAPTURED_STREAM_BYTES) -> tuple[str, str, bool]:
    """解析 Docker non-TTY multiplexed stream，分离 stdout 与 stderr 文本。"""
    out_b, err_b, truncated = demux_docker_stream_bytes(
        data, max_stdout_bytes=max_bytes, max_stderr_bytes=max_bytes
    )
    return (
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
        truncated,
    )


def _docker_client_kwargs(docker_url: str, *, timeout: float = 30.0) -> dict[str, Any]:
    raw = (docker_url or "").strip()
    if not raw:
        raise SandboxError("未配置 SANDBOX_DOCKER_URL，内置沙箱不可用")
    if raw.startswith("unix://"):
        sock_path = raw[len("unix://") :]
        if not sock_path:
            raise SandboxError("SANDBOX_DOCKER_URL unix 路径无效")
        return {
            "base_url": "http://docker",
            "transport": httpx.AsyncHTTPTransport(uds=sock_path),
            "timeout": httpx.Timeout(timeout, connect=10.0),
        }
    if raw.startswith("http://") or raw.startswith("https://"):
        return {
            "base_url": raw.rstrip("/"),
            "timeout": httpx.Timeout(timeout, connect=10.0),
        }
    raise SandboxError("SANDBOX_DOCKER_URL 仅支持 http://、https:// 或 unix:// 协议")


def _extract_docker_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict) and payload.get("message"):
            return str(payload["message"])
    except Exception:  # noqa: BLE001
        pass
    text = (response.text or "").strip()
    return text[:300] or f"HTTP {response.status_code}"


def _build_files_tar(entries: list[tuple[str, bytes, int]], *, compressed: bool = True) -> bytes:
    """将 [(arcname, data, mode), ...] 打包为 tar(.gz) 字节流，供容器内安全解压。"""
    buf = io.BytesIO()
    now = int(time.time())
    seen_dirs: set[str] = set()
    open_kwargs: dict[str, Any] = {"fileobj": buf, "mode": "w:gz", "compresslevel": 1} if compressed else {"fileobj": buf, "mode": "w"}
    with tarfile.open(**open_kwargs) as tf:
        for arcname, raw, mode in entries:
            clean = arcname.lstrip("/")
            parts = clean.split("/")
            for idx in range(1, len(parts)):
                parent = "/".join(parts[:idx])
                if parent and parent not in seen_dirs:
                    seen_dirs.add(parent)
                    dinfo = tarfile.TarInfo(name=parent)
                    dinfo.type = tarfile.DIRTYPE
                    dinfo.mode = 0o755
                    dinfo.uid = 1000
                    dinfo.gid = 1000
                    dinfo.mtime = now
                    tf.addfile(dinfo)
            finfo = tarfile.TarInfo(name=clean)
            finfo.type = tarfile.REGTYPE
            finfo.size = len(raw)
            finfo.mode = mode
            finfo.uid = 1000
            finfo.gid = 1000
            finfo.mtime = now
            tf.addfile(finfo, io.BytesIO(raw))
    return buf.getvalue()


def _extract_single_file_from_tar(tar_bytes: bytes, *, max_bytes: int) -> tuple[str, bytes]:
    """从 tar 中提取单个常规文件，拒绝目录与符号链接（供离线工具与单测复用）。"""
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
            members = tf.getmembers()
            if not members:
                raise SandboxError("导出失败：目标文件不存在")
            target = members[0]
            if target.isdir():
                raise SandboxError("导出路径是目录，请先打包成 zip/tar 或指定具体文件路径")
            if target.issym() or target.islnk():
                raise SandboxError("出于安全限制，不允许直接导出符号链接，请导出真实文件")
            if not target.isfile():
                raise SandboxError("目标不是常规文件，无法导出")
            if target.size > max_bytes:
                raise SandboxError(
                    f"文件超过导出大小上限（{ext_files.format_size_label(max_bytes)}）"
                )
            extracted = tf.extractfile(target)
            if extracted is None:
                raise SandboxError("无法读取导出文件内容")
            data = extracted.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise SandboxError(
                    f"文件超过导出大小上限（{ext_files.format_size_label(max_bytes)}）"
                )
            if not data:
                raise SandboxError("导出文件内容为空")
            return posixpath.basename(target.name) or "output.bin", data
    except SandboxError:
        raise
    except (tarfile.TarError, OSError, EOFError) as error:
        raise SandboxError(f"解析导出文件失败：{error}") from error


class _IncrementalDockerDemuxer:
    """流式解析 Docker non-TTY multiplexed frames，避免大文件导出时双倍缓冲。"""

    def __init__(self, *, max_stdout_bytes: int, max_stderr_bytes: int) -> None:
        self._max_stdout = max_stdout_bytes
        self._max_stderr = max_stderr_bytes
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.truncated = False
        self._pending = bytearray()
        self._in_frame_type: int | None = None
        self._in_frame_remaining = 0
        self._parsed_any = False
        self._raw_fallback = False

    def _append(self, stream_type: int, data: bytes | memoryview) -> None:
        if stream_type == 2:
            target = self.stderr
            limit = self._max_stderr
        else:
            target = self.stdout
            limit = self._max_stdout
        remaining = limit - len(target)
        if remaining > 0:
            target.extend(data[:remaining])
            if len(data) > remaining:
                self.truncated = True
        else:
            self.truncated = True

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self._raw_fallback:
            self._append(1, chunk)
            return
        self._pending.extend(chunk)
        pos = 0
        total = len(self._pending)
        while pos < total:
            if self._in_frame_remaining > 0:
                take = min(self._in_frame_remaining, total - pos)
                self._append(self._in_frame_type or 1, self._pending[pos : pos + take])
                pos += take
                self._in_frame_remaining -= take
                continue
            if total - pos < 8:
                break
            stream_type = self._pending[pos]
            if stream_type not in (0, 1, 2) or self._pending[pos + 1 : pos + 4] != b"\x00\x00\x00":
                if not self._parsed_any:
                    self._raw_fallback = True
                    self._append(1, self._pending[pos:])
                    pos = total
                else:
                    pos = total
                break
            frame_len = struct.unpack(">I", self._pending[pos + 4 : pos + 8])[0]
            pos += 8
            self._parsed_any = True
            self._in_frame_type = stream_type
            self._in_frame_remaining = frame_len
        if pos:
            del self._pending[:pos]


class SandboxManager:
    """按 conversation_id 维护 Docker 会话沙箱容器池。"""

    def __init__(self) -> None:
        self._sessions: dict[str, SandboxSession] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._pool_lock = asyncio.Lock()

    def _conv_lock(self, conversation_id: str) -> asyncio.Lock:
        lock = self._locks.get(conversation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[conversation_id] = lock
        return lock

    def is_configured(self) -> bool:
        return bool(get_settings().sandbox_docker_url.strip())

    def active_count(self) -> int:
        return len(self._sessions)

    def _client(self, *, timeout: float = 30.0) -> httpx.AsyncClient:
        settings = get_settings()
        return httpx.AsyncClient(**_docker_client_kwargs(settings.sandbox_docker_url, timeout=timeout))

    async def health_status(self) -> dict[str, Any]:
        settings = get_settings()
        url = settings.sandbox_docker_url.strip()
        image = settings.sandbox_image.strip() or "xapi-sandbox:latest"
        base = {
            "configured": bool(url),
            "docker_url": url,
            "image": image,
            "reachable": False,
            "docker_version": "",
            "image_ready": None,
            "active_containers": self.active_count(),
            "max_containers": int(settings.sandbox_max_containers),
            "memory_mb": int(settings.sandbox_memory_mb),
            "cpu_cores": float(settings.sandbox_cpu_cores),
            "idle_ttl_seconds": int(settings.sandbox_idle_ttl_seconds),
            "error": "",
        }
        if not url:
            return base
        try:
            async with self._client(timeout=6.0) as client:
                ping = await client.get("/_ping")
                if ping.status_code != 200:
                    base["error"] = f"Docker 守护进程响应异常：{_extract_docker_error(ping)}"
                    return base
                base["reachable"] = True
                ver = await client.get("/version")
                if ver.status_code == 200:
                    with suppress(Exception):
                        base["docker_version"] = str(ver.json().get("Version") or "")
                # 尝试检查沙箱镜像是否已构建；若 docker-socket-proxy 禁用 IMAGES=1 会返回 403，此时置 None 不误报
                img = await client.get(f"/images/{quote(image, safe='')}/json")
                if img.status_code == 200:
                    base["image_ready"] = True
                elif img.status_code == 404:
                    base["image_ready"] = False
                    base["error"] = (
                        f"沙箱镜像 {image} 尚未构建，请在服务器执行："
                        "docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --build"
                    )
                else:
                    base["image_ready"] = None
        except Exception as error:  # noqa: BLE001
            base["error"] = f"无法连接 Docker API：{error}"
        return base

    async def _destroy_container(self, container_id: str) -> None:
        if not container_id or not self.is_configured():
            return
        with suppress(Exception):
            async with self._client(timeout=15.0) as client:
                await client.delete(f"/containers/{container_id}", params={"force": "true"})

    async def _is_container_running(self, container_id: str) -> bool:
        try:
            async with self._client(timeout=8.0) as client:
                resp = await client.get(f"/containers/{container_id}/json")
                if resp.status_code != 200:
                    return False
                state = resp.json().get("State") or {}
                return bool(state.get("Running"))
        except Exception:  # noqa: BLE001
            return False

    async def _create_container(
        self,
        *,
        conversation_id: str,
        admin_id: int,
        allow_network: bool,
    ) -> SandboxSession:
        settings = get_settings()
        image = settings.sandbox_image.strip() or "xapi-sandbox:latest"
        memory_bytes = max(128, int(settings.sandbox_memory_mb)) * 1024 * 1024
        nano_cpus = max(100_000_000, int(float(settings.sandbox_cpu_cores) * 1_000_000_000))
        pids_limit = max(16, int(settings.sandbox_pids_limit))
        safe_conv = "".join(ch for ch in conversation_id.lower() if ch.isalnum())[:12] or "conv"
        container_name = f"xapi-sbx-{safe_conv}-{secrets.token_hex(3)}"

        # 注意：WorkingDir 必须设为 /workspace（tmpfs 挂载点本身），
        # 不能设为 /workspace/work，否则 runc 在挂载空 tmpfs 后会以 root:root 建目录导致 UID 1000 不可写。
        create_body: dict[str, Any] = {
            "Image": image,
            "Cmd": [
                "/bin/sh",
                "-c",
                "mkdir -p /workspace/inputs /workspace/outputs /workspace/skills /workspace/work && exec sleep infinity",
            ],
            "User": "1000:1000",
            "WorkingDir": SANDBOX_WORKSPACE,
            "Env": [
                "HOME=/workspace",
                "LANG=C.UTF-8",
                "LC_ALL=C.UTF-8",
                "PYTHONDONTWRITEBYTECODE=1",
                "PYTHONUNBUFFERED=1",
            ],
            "Labels": {
                SANDBOX_LABEL_KEY: SANDBOX_LABEL_VALUE,
                "xapi.conversation_id": conversation_id[:64],
                "xapi.admin_id": str(admin_id),
            },
            "HostConfig": {
                "AutoRemove": True,
                "ReadonlyRootfs": True,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
                "NetworkMode": "bridge" if allow_network else "none",
                "Memory": memory_bytes,
                "MemorySwap": memory_bytes,
                "NanoCpus": nano_cpus,
                "PidsLimit": pids_limit,
                "Tmpfs": {
                    "/workspace": "rw,nosuid,nodev,size=1024m,uid=1000,gid=1000",
                    "/tmp": "rw,noexec,nosuid,nodev,size=256m,uid=1000,gid=1000",
                },
            },
        }

        async with self._client(timeout=30.0) as client:
            resp = await client.post(
                "/containers/create",
                params={"name": container_name},
                json=create_body,
            )
            if resp.status_code == 404:
                raise SandboxError(
                    f"沙箱镜像 {image} 不存在，请在服务器执行："
                    "docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --build"
                )
            if resp.status_code not in (200, 201):
                raise SandboxError(f"创建沙箱容器失败：{_extract_docker_error(resp)}")
            container_id = str(resp.json().get("Id") or "").strip()
            if not container_id:
                raise SandboxError("Docker 未返回容器 ID")

            start_resp = await client.post(f"/containers/{container_id}/start")
            if start_resp.status_code not in (200, 204, 304):
                await self._destroy_container(container_id)
                raise SandboxError(f"启动沙箱容器失败：{_extract_docker_error(start_resp)}")

        # 同步在容器挂载命名空间内确保标准工作区目录已就绪（绕开 Docker PUT /archive 对 ReadonlyRootfs 的拒绝）
        try:
            init_code, _out, init_err, _trunc, timed_out = await self._raw_exec(
                container_id,
                cmd=[
                    "/bin/sh",
                    "-c",
                    "mkdir -p /workspace/inputs /workspace/outputs /workspace/skills /workspace/work",
                ],
                workdir=SANDBOX_WORKSPACE,
                timeout_seconds=15,
            )
            if timed_out or init_code != 0:
                await self._destroy_container(container_id)
                raise SandboxError(f"初始化沙箱工作区失败：{init_err.strip() or f'exit {init_code}'}")
        except SandboxError:
            await self._destroy_container(container_id)
            raise

        now = time.monotonic()
        default_ttl = max(
            MIN_SANDBOX_TTL_SECONDS,
            min(int(settings.sandbox_idle_ttl_seconds), MAX_SANDBOX_TTL_SECONDS),
        )
        return SandboxSession(
            conversation_id=conversation_id,
            admin_id=admin_id,
            container_id=container_id,
            container_name=container_name,
            allow_network=allow_network,
            created_at=now,
            last_used_at=now,
            ttl_seconds=default_ttl,
            expires_at=now + default_ttl,
            created_at_wall=time.time(),
        )

    async def _evict_if_full(self, exclude_conversation_id: str) -> None:
        settings = get_settings()
        cap = max(1, int(settings.sandbox_max_containers))
        victim: SandboxSession | None = None
        async with self._pool_lock:
            if len(self._sessions) < cap:
                return
            candidates = [
                sess for cid, sess in self._sessions.items() if cid != exclude_conversation_id
            ]
            if not candidates:
                return
            victim = min(candidates, key=lambda item: item.last_used_at)
            self._sessions.pop(victim.conversation_id, None)
        if victim is not None:
            await self._destroy_container(victim.container_id)

    def _touch_session(self, sess: SandboxSession) -> None:
        now = time.monotonic()
        sess.last_used_at = now
        sess.expires_at = max(sess.expires_at, now + sess.ttl_seconds)

    def _lifecycle_dict(self, sess: SandboxSession | None) -> dict[str, Any]:
        settings = get_settings()
        default_ttl = max(
            MIN_SANDBOX_TTL_SECONDS,
            min(int(settings.sandbox_idle_ttl_seconds), MAX_SANDBOX_TTL_SECONDS),
        )
        if sess is None:
            return {
                "running": False,
                "container_id": "",
                "network_enabled": False,
                "ttl_seconds": default_ttl,
                "remaining_seconds": 0,
                "expires_at": None,
                "created_at": None,
            }
        now = time.monotonic()
        remaining = max(0, int(sess.expires_at - now))
        wall_expires = datetime.fromtimestamp(time.time() + remaining, tz=UTC).isoformat()
        wall_created = datetime.fromtimestamp(sess.created_at_wall, tz=UTC).isoformat()
        return {
            "running": True,
            "container_id": sess.container_id[:12],
            "network_enabled": sess.allow_network,
            "ttl_seconds": int(sess.ttl_seconds),
            "remaining_seconds": remaining,
            "expires_at": wall_expires,
            "created_at": wall_created,
        }

    async def _ensure_session(
        self,
        *,
        conversation_id: str,
        admin_id: int,
        allow_network: bool,
    ) -> SandboxSession:
        existing = self._sessions.get(conversation_id)
        if existing is not None:
            if existing.allow_network == allow_network and await self._is_container_running(
                existing.container_id
            ):
                self._touch_session(existing)
                return existing
            async with self._pool_lock:
                self._sessions.pop(conversation_id, None)
            await self._destroy_container(existing.container_id)

        await self._evict_if_full(conversation_id)
        session = await self._create_container(
            conversation_id=conversation_id,
            admin_id=admin_id,
            allow_network=allow_network,
        )
        async with self._pool_lock:
            self._sessions[conversation_id] = session
        return session

    def _collect_attachment_sync_entries(
        self,
        db: Session,
        *,
        admin_id: int,
        conversation_id: str,
        already_synced: dict[str, str],
    ) -> tuple[list[tuple[str, bytes, int]], dict[str, str]]:
        """收集尚未同步进沙箱的新附件，返回 (tar entries, updated mapping)。"""
        items = list_conversation_attachments(db, admin_id, conversation_id, limit=50)
        mapping = dict(already_synced)
        used_names = {posixpath.basename(p) for p in mapping.values()}
        entries: list[tuple[str, bytes, int]] = []
        changed = False

        for item in items:
            att_id = str(item.get("id") or "")
            if not att_id or att_id in mapping:
                continue
            row = db.get(AssistantAttachment, att_id)
            if row is None:
                continue
            local = resolve_attachment_local_path(db, row)
            if local is None or not local.is_file():
                continue
            try:
                size = local.stat().st_size
                if size <= 0 or size > MAX_SYNC_ATTACHMENT_BYTES:
                    continue
                raw = local.read_bytes()
            except OSError:
                continue

            safe_name = ext_files.sanitize_filename(row.filename, fallback=f"{att_id[:8]}.bin")
            if safe_name in used_names:
                stem = Path(safe_name).stem
                suffix = Path(safe_name).suffix
                safe_name = f"{stem}_{att_id[:6]}{suffix}"
            used_names.add(safe_name)
            container_path = f"{SANDBOX_WORKSPACE}/inputs/{safe_name}"
            mapping[att_id] = container_path
            entries.append((f"inputs/{safe_name}", raw, 0o644))
            changed = True

        if changed:
            manifest = [
                {
                    "attachment_id": item["id"],
                    "filename": item.get("filename"),
                    "content_type": item.get("content_type"),
                    "size_bytes": item.get("size_bytes"),
                    "path": mapping.get(item["id"], ""),
                }
                for item in items
                if item.get("id") in mapping
            ]
            entries.append(
                (
                    "inputs/_manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
                    0o644,
                )
            )
        return entries, mapping

    def _collect_skill_sync_entries(
        self,
        db: Session,
        *,
        allowed_skill_slugs: set[str],
        already_synced: set[str],
    ) -> tuple[list[tuple[str, bytes, int]], set[str], list[str]]:
        """收集用户新披露的 Skills 文件与已取消披露的 Skill slug 列表。"""
        to_add = sorted(allowed_skill_slugs - already_synced)
        to_remove = sorted(already_synced - allowed_skill_slugs)
        entries: list[tuple[str, bytes, int]] = []
        added: set[str] = set()
        if to_add:
            rows = db.scalars(select(Skill).where(Skill.slug.in_(to_add))).all()
            for skill in rows:
                slug = skill.slug
                files = list_skill_files(skill)
                total_bytes = 0
                skill_entries: list[tuple[str, bytes, int]] = []
                for fitem in files[:40]:
                    rel = str(fitem.get("path") or "").strip().lstrip("/")
                    if not rel or ".." in rel.split("/"):
                        continue
                    try:
                        raw, _media_type = read_skill_file(skill, rel)
                    except Exception:  # noqa: BLE001
                        continue
                    if total_bytes + len(raw) > MAX_SYNC_SKILL_BYTES:
                        break
                    total_bytes += len(raw)
                    skill_entries.append((f"skills/{slug}/{rel}", raw, 0o444))
                if skill_entries:
                    entries.extend(skill_entries)
                    added.add(slug)
        return entries, added, to_remove

    async def _put_archive(self, container_id: str, entries: list[tuple[str, bytes, int]]) -> None:
        """通过容器内 exec 将压缩 tar 安全解压到 /workspace tmpfs（兼容 ReadonlyRootfs）。"""
        if not entries:
            return
        tgz_bytes = await asyncio.to_thread(_build_files_tar, entries, compressed=True)
        b64_text = base64.b64encode(tgz_bytes).decode("ascii")
        batch_limit = _ENV_CHUNK_CHARS * _ENV_CHUNKS_PER_EXEC

        def _env_for_slice(slice_text: str) -> list[str]:
            return [
                f"XAPI_B64_{idx}={slice_text[pos : pos + _ENV_CHUNK_CHARS]}"
                for idx, pos in enumerate(range(0, len(slice_text), _ENV_CHUNK_CHARS))
            ]

        if len(b64_text) <= batch_limit:
            code, _out, err, _trunc, timed_out = await self._raw_exec(
                container_id,
                cmd=["python3", "-c", _EXTRACT_INLINE_PY],
                workdir=SANDBOX_WORKSPACE,
                timeout_seconds=60,
                env=_env_for_slice(b64_text),
            )
            if timed_out or code != 0:
                raise SandboxError(f"同步文件到沙箱失败：{err.strip() or f'exit {code}'}")
            return

        # 大文件分块写入 /workspace 临时压缩包后一次性解压并删除
        tmp_archive = f"{SANDBOX_WORKSPACE}/.xapi_sync_{secrets.token_hex(6)}.tgz"
        try:
            for batch_idx, start in enumerate(range(0, len(b64_text), batch_limit)):
                slice_text = b64_text[start : start + batch_limit]
                mode = "wb" if batch_idx == 0 else "ab"
                code, _out, err, _trunc, timed_out = await self._raw_exec(
                    container_id,
                    cmd=["python3", "-c", _APPEND_CHUNK_PY, tmp_archive, mode],
                    workdir=SANDBOX_WORKSPACE,
                    timeout_seconds=60,
                    env=_env_for_slice(slice_text),
                )
                if timed_out or code != 0:
                    raise SandboxError(f"同步大文件到沙箱失败：{err.strip() or f'exit {code}'}")
            code, _out, err, _trunc, timed_out = await self._raw_exec(
                container_id,
                cmd=["python3", "-c", _EXTRACT_FILE_PY, tmp_archive],
                workdir=SANDBOX_WORKSPACE,
                timeout_seconds=60,
            )
            if timed_out or code != 0:
                raise SandboxError(f"解压沙箱同步文件失败：{err.strip() or f'exit {code}'}")
        except Exception:
            with suppress(Exception):
                await self._raw_exec(
                    container_id,
                    cmd=["/bin/sh", "-c", f"rm -f -- {tmp_archive}"],
                    workdir=SANDBOX_WORKSPACE,
                    timeout_seconds=10,
                )
            raise

    async def _raw_exec_bytes(
        self,
        container_id: str,
        *,
        cmd: list[str],
        workdir: str = SANDBOX_DEFAULT_WORKDIR,
        timeout_seconds: int = 60,
        env: list[str] | None = None,
        max_stdout_bytes: int = MAX_CAPTURED_STREAM_BYTES,
        max_stderr_bytes: int = MAX_CAPTURED_STREAM_BYTES,
    ) -> tuple[int, bytes, bytes, bool, bool]:
        """在指定容器内执行命令，返回 (exit_code, stdout_bytes, stderr_bytes, truncated, timed_out)。"""
        exec_body: dict[str, Any] = {
            "AttachStdout": True,
            "AttachStderr": True,
            "Tty": False,
            "User": "1000:1000",
            "WorkingDir": workdir,
            "Cmd": cmd,
        }
        if env:
            exec_body["Env"] = env

        async with self._client(timeout=float(timeout_seconds) + 15.0) as client:
            create_resp = await client.post(
                f"/containers/{container_id}/exec",
                json=exec_body,
            )
            if create_resp.status_code not in (200, 201):
                raise SandboxError(f"创建沙箱命令失败：{_extract_docker_error(create_resp)}")
            exec_id = str(create_resp.json().get("Id") or "").strip()
            if not exec_id:
                raise SandboxError("Docker 未返回 exec ID")

            timed_out = False
            demuxer = _IncrementalDockerDemuxer(
                max_stdout_bytes=max_stdout_bytes,
                max_stderr_bytes=max_stderr_bytes,
            )

            async def _run_stream() -> None:
                async with client.stream(
                    "POST",
                    f"/exec/{exec_id}/start",
                    json={"Detach": False, "Tty": False},
                    headers={"Content-Type": "application/json"},
                ) as stream_resp:
                    if stream_resp.status_code not in (200, 201):
                        body = await stream_resp.aread()
                        raise SandboxError(
                            f"启动沙箱命令失败：HTTP {stream_resp.status_code} {body[:200].decode('utf-8', errors='replace')}"
                        )
                    async for chunk in stream_resp.aiter_bytes():
                        demuxer.feed(chunk)

            try:
                await asyncio.wait_for(_run_stream(), timeout=float(timeout_seconds))
            except TimeoutError:
                timed_out = True

            if timed_out:
                return 124, bytes(demuxer.stdout), bytes(demuxer.stderr), demuxer.truncated, True

            inspect_resp = await client.get(f"/exec/{exec_id}/json")
            exit_code = 0
            if inspect_resp.status_code == 200:
                with suppress(Exception):
                    raw_code = inspect_resp.json().get("ExitCode")
                    if isinstance(raw_code, int):
                        exit_code = raw_code
            return exit_code, bytes(demuxer.stdout), bytes(demuxer.stderr), demuxer.truncated, False

    async def _raw_exec(
        self,
        container_id: str,
        *,
        cmd: list[str],
        workdir: str = SANDBOX_DEFAULT_WORKDIR,
        timeout_seconds: int = 60,
        env: list[str] | None = None,
    ) -> tuple[int, str, str, bool, bool]:
        """在指定容器内执行命令，返回 (exit_code, stdout, stderr, truncated, timed_out)。"""
        exit_code, out_b, err_b, truncated, timed_out = await self._raw_exec_bytes(
            container_id,
            cmd=cmd,
            workdir=workdir,
            timeout_seconds=timeout_seconds,
            env=env,
            max_stdout_bytes=MAX_CAPTURED_STREAM_BYTES,
            max_stderr_bytes=MAX_CAPTURED_STREAM_BYTES,
        )
        return (
            exit_code,
            out_b.decode("utf-8", errors="replace"),
            err_b.decode("utf-8", errors="replace"),
            truncated,
            timed_out,
        )

    async def exec_command(
        self,
        db_factory: Callable[[], Session],
        *,
        conversation_id: str,
        admin_id: int,
        command: str,
        workdir: str = SANDBOX_DEFAULT_WORKDIR,
        timeout_seconds: int = 60,
        allow_network: bool = False,
        allowed_skill_slugs: set[str] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        if not self.is_configured():
            raise SandboxError("服务端尚未配置 SANDBOX_DOCKER_URL，沙箱终端不可用")
        cmd_text = (command or "").strip()
        if not cmd_text:
            raise SandboxError("请提供要执行的 command 命令")
        norm_workdir = normalize_sandbox_path(workdir, default=SANDBOX_DEFAULT_WORKDIR)
        settings = get_settings()
        max_timeout = max(30, min(int(settings.sandbox_exec_timeout_seconds), 300))
        clamped_timeout = max(5, min(int(timeout_seconds or 60), max_timeout))

        lock = self._conv_lock(conversation_id)
        started = time.perf_counter()
        async with lock:
            if on_progress is not None:
                await on_progress({"message": "准备沙箱环境…"})
            sess = await self._ensure_session(
                conversation_id=conversation_id,
                admin_id=admin_id,
                allow_network=allow_network,
            )

            # 同步会话附件 + 用户显式披露的 Skills
            def _load_sync_payload() -> tuple[
                list[tuple[str, bytes, int]],
                dict[str, str],
                list[tuple[str, bytes, int]],
                set[str],
                list[str],
            ]:
                db = db_factory()
                try:
                    att_entries, updated_map = self._collect_attachment_sync_entries(
                        db,
                        admin_id=admin_id,
                        conversation_id=conversation_id,
                        already_synced=sess.synced_attachments,
                    )
                    skill_entries, added_skills, removed_skills = self._collect_skill_sync_entries(
                        db,
                        allowed_skill_slugs=allowed_skill_slugs or set(),
                        already_synced=sess.synced_skills,
                    )
                    return att_entries, updated_map, skill_entries, added_skills, removed_skills
                finally:
                    db.close()

            att_entries, updated_map, skill_entries, added_skills, removed_skills = (
                await asyncio.to_thread(_load_sync_payload)
            )
            if removed_skills:
                rm_targets = " ".join(
                    f"{SANDBOX_WORKSPACE}/skills/{slug}"
                    for slug in removed_skills
                    if slug and "/" not in slug and ".." not in slug
                )
                if rm_targets:
                    with suppress(Exception):
                        await self._raw_exec(
                            sess.container_id,
                            cmd=["/bin/bash", "-lc", f"rm -rf -- {rm_targets}"],
                            workdir=SANDBOX_WORKSPACE,
                            timeout_seconds=10,
                        )
                sess.synced_skills -= set(removed_skills)

            combined_entries = [*att_entries, *skill_entries]
            if combined_entries:
                if on_progress is not None:
                    await on_progress({"message": f"同步 {len(combined_entries)} 个文件到沙箱…"})
                await self._put_archive(sess.container_id, combined_entries)
                sess.synced_attachments = updated_map
                sess.synced_skills |= added_skills

            if on_progress is not None:
                await on_progress({"message": f"执行命令：{cmd_text[:60]}"})

            exit_code, stdout, stderr, truncated, timed_out = await self._raw_exec(
                sess.container_id,
                cmd=["/bin/bash", "-lc", cmd_text],
                workdir=norm_workdir,
                timeout_seconds=clamped_timeout,
            )
            self._touch_session(sess)

            if timed_out:
                with suppress(Exception):
                    await self._raw_exec(
                        sess.container_id,
                        cmd=["/bin/bash", "-lc", "pkill -9 -u 1000 -f -v 'sleep infinity' 2>/dev/null || true"],
                        workdir=SANDBOX_WORKSPACE,
                        timeout_seconds=5,
                    )

            auto_artifacts: list[dict[str, Any]] = []
            if not timed_out:
                auto_artifacts = await self._auto_stage_outputs_locked(
                    db_factory,
                    sess,
                    conversation_id=conversation_id,
                    admin_id=admin_id,
                )

        duration_ms = int((time.perf_counter() - started) * 1000)
        result_dict: dict[str, Any] = {
            "command": cmd_text,
            "workdir": norm_workdir,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": truncated,
            "timed_out": timed_out,
            "duration_ms": duration_ms,
            "container_id": sess.container_id[:12],
            "network_enabled": sess.allow_network,
            "inputs": dict(sess.synced_attachments),
        }
        if auto_artifacts:
            result_dict["artifacts"] = auto_artifacts
        return result_dict

    async def _list_files_locked(
        self, container_id: str, dirs: list[str]
    ) -> list[dict[str, Any]]:
        code, out, _err, _trunc, timed_out = await self._raw_exec(
            container_id,
            cmd=["python3", "-c", _LIST_WORKSPACE_PY, *dirs],
            workdir=SANDBOX_WORKSPACE,
            timeout_seconds=10,
        )
        if timed_out or code != 0 or not out.strip():
            return []
        try:
            parsed = json.loads(out)
        except ValueError:
            return []
        if not isinstance(parsed, list):
            return []
        items: list[dict[str, Any]] = []
        for entry in parsed:
            if not isinstance(entry, dict):
                continue
            size = int(entry.get("size_bytes") or 0)
            items.append(
                {
                    "path": str(entry.get("path") or ""),
                    "rel": str(entry.get("rel") or ""),
                    "dir": str(entry.get("dir") or ""),
                    "name": str(entry.get("name") or ""),
                    "size_bytes": size,
                    "size_label": ext_files.format_size_label(size),
                    "mtime_ns": int(entry.get("mtime_ns") or 0),
                }
            )
        return items

    async def _auto_stage_outputs_locked(
        self,
        db_factory: Callable[[], Session],
        sess: SandboxSession,
        *,
        conversation_id: str,
        admin_id: int,
    ) -> list[dict[str, Any]]:
        """自动扫描 /workspace/outputs/ 的新增或变更文件并导出到会话暂存区。"""
        settings = get_settings()
        max_bytes = max(1024 * 1024, int(settings.sandbox_max_export_bytes))
        files = await self._list_files_locked(sess.container_id, ["outputs"])
        staged: list[dict[str, Any]] = []
        for item in files:
            if len(staged) >= MAX_AUTO_STAGE_PER_EXEC:
                break
            path = item["path"]
            size = item["size_bytes"]
            mtime_ns = item["mtime_ns"]
            if not path or size <= 0 or size > max_bytes:
                continue
            sig = (size, mtime_ns)
            if sess.exported_output_signatures.get(path) == sig:
                continue
            try:
                exported = await self._export_file_locked(
                    db_factory,
                    sess,
                    conversation_id=conversation_id,
                    admin_id=admin_id,
                    norm_path=path,
                    filename="",
                )
            except SandboxError:
                continue
            sess.exported_output_signatures[path] = sig
            artifacts = exported.get("artifacts") or []
            if artifacts:
                staged.append(artifacts[0])
        return staged

    async def list_workspace(self, conversation_id: str) -> dict[str, Any]:
        """返回当前会话运行中沙箱的实时文件列表与生命周期信息（未启动容器时返回 running=False）。"""
        if not self.is_configured():
            return {**self._lifecycle_dict(None), "files": []}
        lock = self._conv_lock(conversation_id)
        async with lock:
            sess = self._sessions.get(conversation_id)
            if sess is None or not await self._is_container_running(sess.container_id):
                if sess is not None:
                    async with self._pool_lock:
                        self._sessions.pop(conversation_id, None)
                return {**self._lifecycle_dict(None), "files": []}
            files = await self._list_files_locked(
                sess.container_id, ["outputs", "work", "inputs", "skills"]
            )
            return {
                **self._lifecycle_dict(sess),
                "files": files,
            }

    async def update_session_lifecycle(
        self,
        conversation_id: str,
        *,
        extend_seconds: int | None = None,
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        """续期或重设当前会话运行中沙箱容器的过期时间。"""
        if extend_seconds is None and ttl_seconds is None:
            raise SandboxError("请提供 extend_seconds（续期秒数）或 ttl_seconds（过期秒数）")
        lock = self._conv_lock(conversation_id)
        async with lock:
            sess = self._sessions.get(conversation_id)
            if sess is None or not await self._is_container_running(sess.container_id):
                if sess is not None:
                    async with self._pool_lock:
                        self._sessions.pop(conversation_id, None)
                raise SandboxError("当前会话没有运行中的沙箱容器")
            now = time.monotonic()
            if ttl_seconds is not None:
                if ttl_seconds < MIN_SANDBOX_TTL_SECONDS or ttl_seconds > MAX_SANDBOX_TTL_SECONDS:
                    raise SandboxError(
                        f"过期时间必须在 {MIN_SANDBOX_TTL_SECONDS // 60} 分钟到 {MAX_SANDBOX_TTL_SECONDS // 3600} 小时之间"
                    )
                sess.ttl_seconds = int(ttl_seconds)
                sess.expires_at = now + sess.ttl_seconds
            if extend_seconds is not None:
                if extend_seconds < MIN_SANDBOX_TTL_SECONDS or extend_seconds > MAX_SANDBOX_TTL_SECONDS:
                    raise SandboxError(
                        f"续期时长必须在 {MIN_SANDBOX_TTL_SECONDS // 60} 分钟到 {MAX_SANDBOX_TTL_SECONDS // 3600} 小时之间"
                    )
                base_deadline = max(now, sess.expires_at)
                sess.expires_at = min(now + MAX_SANDBOX_TTL_SECONDS, base_deadline + int(extend_seconds))
                sess.ttl_seconds = max(sess.ttl_seconds, min(MAX_SANDBOX_TTL_SECONDS, int(sess.expires_at - now)))
            sess.last_used_at = now
            return self._lifecycle_dict(sess)

    async def _export_file_locked(
        self,
        db_factory: Callable[[], Session],
        sess: SandboxSession,
        *,
        conversation_id: str,
        admin_id: int,
        norm_path: str,
        filename: str = "",
    ) -> dict[str, Any]:
        settings = get_settings()
        max_bytes = max(1024 * 1024, int(settings.sandbox_max_export_bytes))
        exit_code, raw, err_b, truncated, timed_out = await self._raw_exec_bytes(
            sess.container_id,
            cmd=["python3", "-c", _EXPORT_FILE_PY, norm_path, str(max_bytes)],
            workdir=SANDBOX_WORKSPACE,
            timeout_seconds=60,
            max_stdout_bytes=max_bytes + 1,
            max_stderr_bytes=8192,
        )
        sess.last_used_at = time.monotonic()

        if timed_out:
            raise SandboxError("从沙箱读取导出文件超时")
        if exit_code != 0:
            err_msg = err_b.decode("utf-8", errors="replace").strip()
            if exit_code == 2 or "ERR:NOT_FOUND" in err_msg:
                raise SandboxError(f"沙箱中不存在该文件：{norm_path}")
            if exit_code == 3 or "ERR:SYMLINK" in err_msg:
                raise SandboxError("出于安全限制，不允许直接导出符号链接，请导出真实文件")
            if exit_code == 4 or "ERR:IS_DIR" in err_msg:
                raise SandboxError("导出路径是目录，请先打包成 zip/tar 或指定具体文件路径")
            if exit_code == 5 or "ERR:NOT_FILE" in err_msg:
                raise SandboxError("目标不是常规文件，无法导出")
            if exit_code == 6 or "ERR:EMPTY" in err_msg:
                raise SandboxError("导出文件内容为空")
            if exit_code == 7 or "ERR:TOO_LARGE" in err_msg:
                raise SandboxError(
                    f"文件超过导出大小上限（{ext_files.format_size_label(max_bytes)}）"
                )
            raise SandboxError(f"从沙箱读取文件失败：{err_msg or f'exit {exit_code}'}")
        if truncated or len(raw) > max_bytes:
            raise SandboxError(
                f"文件超过导出大小上限（{ext_files.format_size_label(max_bytes)}）"
            )
        if not raw:
            raise SandboxError("导出文件内容为空")

        extracted_name = posixpath.basename(norm_path) or "sandbox_output.bin"
        final_name = ext_files.sanitize_filename(filename or extracted_name, fallback="sandbox_output.bin")
        guessed_mime, _ = mimetypes.guess_type(final_name)
        content_type = ext_files.normalize_content_type(guessed_mime or "application/octet-stream")
        sha256_hex = hashlib.sha256(raw).hexdigest()

        def _persist() -> dict[str, Any]:
            db = db_factory()
            try:
                att_id = secrets.token_hex(16)
                dest = attachment_file_path(att_id)
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                dest.write_bytes(raw)
                row = AssistantAttachment(
                    id=att_id,
                    admin_id=admin_id,
                    conversation_id=conversation_id,
                    filename=final_name,
                    content_type=content_type,
                    size_bytes=len(raw),
                    sha256=sha256_hex,
                    source="artifact",
                    meta_json=json.dumps({"sandbox_path": norm_path}, ensure_ascii=False),
                    expires_at=utcnow() + ATTACHMENT_TTL,
                )
                db.add(row)
                db.commit()
                return attachment_payload(row)
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

        info = await asyncio.to_thread(_persist)
        sess.synced_attachments[info["id"]] = norm_path
        return {
            "attachment_id": info["id"],
            "filename": info["filename"],
            "content_type": info["content_type"],
            "size_bytes": info["size_bytes"],
            "size_label": info["size_label"],
            "download_url": info["download_url"],
            "force_download_url": info["force_download_url"],
            "sandbox_path": norm_path,
            "artifacts": [
                {
                    "artifact_id": info["id"],
                    "attachment_id": info["id"],
                    "filename": info["filename"],
                    "content_type": info["content_type"],
                    "size_bytes": info["size_bytes"],
                    "download_url": info["download_url"],
                    "force_download_url": info["force_download_url"],
                    "sandbox_path": norm_path,
                    "expires_at": info["expires_at"],
                }
            ],
        }

    async def export_file(
        self,
        db_factory: Callable[[], Session],
        *,
        conversation_id: str,
        admin_id: int,
        path: str,
        filename: str = "",
    ) -> dict[str, Any]:
        if not self.is_configured():
            raise SandboxError("服务端尚未配置 SANDBOX_DOCKER_URL，沙箱终端不可用")
        norm_path = normalize_sandbox_path(path, default="")
        if norm_path == SANDBOX_WORKSPACE:
            raise SandboxError("请指定要导出的具体文件路径（例如 /workspace/outputs/result.wav）")

        lock = self._conv_lock(conversation_id)
        async with lock:
            sess = self._sessions.get(conversation_id)
            if sess is None or not await self._is_container_running(sess.container_id):
                raise SandboxError("当前会话尚未启动沙箱容器或容器已空闲回收，请先用 sandbox_exec 生成文件")
            return await self._export_file_locked(
                db_factory,
                sess,
                conversation_id=conversation_id,
                admin_id=admin_id,
                norm_path=norm_path,
                filename=filename,
            )

    async def reset_session(self, conversation_id: str) -> bool:
        lock = self._conv_lock(conversation_id)
        async with lock:
            async with self._pool_lock:
                sess = self._sessions.pop(conversation_id, None)
            if sess is None:
                return False
            await self._destroy_container(sess.container_id)
            return True

    async def cleanup_orphans(self) -> int:
        """启动时按标签清理异常退出残留的沙箱容器。"""
        if not self.is_configured():
            return 0
        removed = 0
        try:
            filters = json.dumps({"label": [f"{SANDBOX_LABEL_KEY}={SANDBOX_LABEL_VALUE}"]})
            async with self._client(timeout=15.0) as client:
                resp = await client.get("/containers/json", params={"all": "true", "filters": filters})
                if resp.status_code != 200:
                    return 0
                items = resp.json()
                if not isinstance(items, list):
                    return 0
                for item in items:
                    cid = str(item.get("Id") or "").strip()
                    if not cid:
                        continue
                    del_resp = await client.delete(f"/containers/{cid}", params={"force": "true"})
                    if del_resp.status_code in (200, 204, 404):
                        removed += 1
        except Exception:  # noqa: BLE001
            return removed
        return removed

    async def reap_idle(self) -> int:
        now = time.monotonic()
        expired: list[SandboxSession] = []
        async with self._pool_lock:
            for cid, sess in list(self._sessions.items()):
                deadline = sess.expires_at if sess.expires_at > 0 else (sess.last_used_at + sess.ttl_seconds)
                if now >= deadline:
                    expired.append(self._sessions.pop(cid))
        for sess in expired:
            await self._destroy_container(sess.container_id)
        return len(expired)

    async def reap_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            with suppress(Exception):
                await self.reap_idle()

    async def shutdown(self) -> None:
        async with self._pool_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            await self._destroy_container(sess.container_id)


sandbox_manager = SandboxManager()
