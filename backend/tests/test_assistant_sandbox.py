from __future__ import annotations

import asyncio
import base64
import io
import json
import struct
import tarfile
import wave
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app.assistant.sandbox import (
    SANDBOX_LABEL_KEY,
    SANDBOX_LABEL_VALUE,
    SandboxError,
    SandboxManager,
    _extract_single_file_from_tar,
    _IncrementalDockerDemuxer,
    demux_docker_stream,
    normalize_sandbox_path,
)
from app.config import get_settings, reset_settings


def _make_wav_bytes(duration_frames: int = 800, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * duration_frames)
    return buf.getvalue()


def _docker_frame(stream_type: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxI", stream_type, len(payload)) + payload


def _make_tar_with_file(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        info.mode = 0o644
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class FakeDockerEngine:
    """高保真内存模拟 Docker Engine REST API。

    关键约束（对齐真实 Docker Daemon 行为）：
    - 当容器启用 ReadonlyRootfs=True 时，PUT /containers/{id}/archive 直接返回 403 marked read-only；
    - /workspace 挂在 tmpfs 上时，GET /containers/{id}/archive 同样无法访问，直接返回 404；
    - 校验 exec-based 工作区初始化、内联/分块 tar 同步与二进制流导出。
    """

    def __init__(self, *, image_exists: bool = True) -> None:
        self.image_exists = image_exists
        self.containers: dict[str, dict[str, Any]] = {}
        self.workspace_files: dict[str, dict[str, bytes]] = {}
        self.workspace_symlinks: dict[str, set[str]] = {}
        self.workspace_tmp: dict[str, dict[str, bytearray]] = {}
        self.execs: dict[str, dict[str, Any]] = {}
        self.deleted_ids: list[str] = []
        self._seq = 0

    def _decode_env_b64(self, env_list: list[str]) -> bytes:
        env_map: dict[str, str] = {}
        for item in env_list:
            k, _, v = item.partition("=")
            env_map[k] = v
        parts: list[str] = []
        idx = 0
        while f"XAPI_B64_{idx}" in env_map:
            parts.append(env_map[f"XAPI_B64_{idx}"])
            idx += 1
        return base64.b64decode("".join(parts))

    def _extract_tgz_into_workspace(self, cid: str, raw_tgz: bytes) -> None:
        with tarfile.open(fileobj=io.BytesIO(raw_tgz), mode="r:gz") as tf:
            for member in tf.getmembers():
                if member.isfile():
                    fobj = tf.extractfile(member)
                    if fobj is not None:
                        rel = member.name.lstrip("/")
                        self.workspace_files.setdefault(cid, {})[f"/workspace/{rel}"] = fobj.read()

    def handler(self, request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        path = parsed.path
        qs = parse_qs(parsed.query)
        method = request.method.upper()

        if method == "GET" and path == "/_ping":
            return httpx.Response(200, text="OK")
        if method == "GET" and path == "/version":
            return httpx.Response(200, json={"Version": "27.3.1"})
        if method == "GET" and path.startswith("/images/") and path.endswith("/json"):
            if self.image_exists:
                return httpx.Response(200, json={"Id": "sha256:sandboximg"})
            return httpx.Response(404, json={"message": "No such image"})
        if method == "GET" and path == "/containers/json":
            items = [
                {"Id": cid, "Labels": info["body"].get("Labels", {})}
                for cid, info in self.containers.items()
            ]
            return httpx.Response(200, json=items)
        if method == "POST" and path == "/containers/create":
            self._seq += 1
            cid = f"deadbeef{self._seq:056x}"
            body = json.loads(request.content.decode("utf-8"))
            self.containers[cid] = {
                "name": (qs.get("name") or [""])[0],
                "body": body,
                "running": False,
            }
            self.workspace_files[cid] = {}
            self.workspace_symlinks[cid] = set()
            self.workspace_tmp[cid] = {}
            return httpx.Response(201, json={"Id": cid})
        if method == "POST" and path.startswith("/containers/") and path.endswith("/start"):
            cid = path.split("/")[2]
            if cid not in self.containers:
                return httpx.Response(404, json={"message": "not found"})
            self.containers[cid]["running"] = True
            return httpx.Response(204)
        if method == "GET" and path.startswith("/containers/") and path.endswith("/json"):
            cid = path.split("/")[2]
            info = self.containers.get(cid)
            if info is None:
                return httpx.Response(404, json={"message": "not found"})
            return httpx.Response(200, json={"Id": cid, "State": {"Running": info["running"]}})
        if method == "DELETE" and path.startswith("/containers/"):
            cid = path.split("/")[2]
            self.containers.pop(cid, None)
            self.deleted_ids.append(cid)
            return httpx.Response(204)
        if method == "PUT" and path.startswith("/containers/") and path.endswith("/archive"):
            # 模拟真实 Docker Engine：ReadonlyRootfs=True 直接拒绝 PUT /archive！
            return httpx.Response(403, json={"message": "marked read-only"})
        if method == "GET" and path.startswith("/containers/") and path.endswith("/archive"):
            # 模拟真实 Docker Engine：tmpfs 内容对宿主机 GET /archive 不可见！
            return httpx.Response(404, json={"message": "Could not find the file in container rootfs"})
        if method == "POST" and path.startswith("/containers/") and path.endswith("/exec"):
            cid = path.split("/")[2]
            body = json.loads(request.content.decode("utf-8"))
            self._seq += 1
            exec_id = f"exec_{self._seq}"
            self.execs[exec_id] = {"cid": cid, "body": body, "exit_code": 0}
            return httpx.Response(201, json={"Id": exec_id})
        if method == "POST" and path.startswith("/exec/") and path.endswith("/start"):
            exec_id = path.split("/")[2]
            meta = self.execs[exec_id]
            cid = meta["cid"]
            cmd_list = meta["body"].get("Cmd") or []
            env_list = meta["body"].get("Env") or []

            # 1. 工作区目录初始化命令
            if cmd_list[:2] == ["/bin/sh", "-c"] and "mkdir -p /workspace/inputs" in cmd_list[2]:
                meta["exit_code"] = 0
                return httpx.Response(200, content=b"")

            # 2. Python 同步 / 导出脚本
            if cmd_list[:2] == ["python3", "-c"] and len(cmd_list) >= 3:
                script = cmd_list[2]
                if "tarfile.open(fileobj=io.BytesIO(raw)" in script:
                    self._extract_tgz_into_workspace(cid, self._decode_env_b64(env_list))
                    meta["exit_code"] = 0
                    return httpx.Response(200, content=b"")
                if "target, mode = sys.argv[1], sys.argv[2]" in script:
                    target, mode = cmd_list[3], cmd_list[4]
                    chunk = self._decode_env_b64(env_list)
                    if mode == "wb":
                        self.workspace_tmp[cid][target] = bytearray(chunk)
                    else:
                        self.workspace_tmp[cid].setdefault(target, bytearray()).extend(chunk)
                    meta["exit_code"] = 0
                    return httpx.Response(200, content=b"")
                if "archive_path = sys.argv[1]" in script:
                    archive_path = cmd_list[3]
                    raw_tgz = bytes(self.workspace_tmp[cid].pop(archive_path, bytearray()))
                    self._extract_tgz_into_workspace(cid, raw_tgz)
                    meta["exit_code"] = 0
                    return httpx.Response(200, content=b"")
                if "ERR:NOT_FOUND" in script and len(cmd_list) >= 5:
                    target_path = cmd_list[3]
                    lim = int(cmd_list[4])
                    if target_path in self.workspace_symlinks.get(cid, set()):
                        meta["exit_code"] = 3
                        return httpx.Response(200, content=_docker_frame(2, b"ERR:SYMLINK"))
                    raw = self.workspace_files.get(cid, {}).get(target_path)
                    if raw is None:
                        meta["exit_code"] = 2
                        return httpx.Response(200, content=_docker_frame(2, b"ERR:NOT_FOUND"))
                    if len(raw) == 0:
                        meta["exit_code"] = 6
                        return httpx.Response(200, content=_docker_frame(2, b"ERR:EMPTY"))
                    if len(raw) > lim:
                        meta["exit_code"] = 7
                        return httpx.Response(200, content=_docker_frame(2, f"ERR:TOO_LARGE:{len(raw)}".encode()))
                    meta["exit_code"] = 0
                    # 分多个帧返回，顺带验证流式解包器
                    mid = max(1, len(raw) // 2)
                    stream = _docker_frame(1, raw[:mid]) + _docker_frame(1, raw[mid:])
                    return httpx.Response(200, content=stream)
                if "dirs = sys.argv[1:]" in script:
                    want_dirs = set(cmd_list[3:] or ["outputs", "work", "inputs", "skills"])
                    listed: list[dict[str, Any]] = []
                    for fpath, content in sorted(self.workspace_files.get(cid, {}).items()):
                        if not fpath.startswith("/workspace/"):
                            continue
                        rel = fpath[len("/workspace/") :]
                        top = rel.split("/", 1)[0]
                        if top not in want_dirs:
                            continue
                        name = rel.rsplit("/", 1)[-1]
                        if name.startswith(".") or (top == "inputs" and name == "_manifest.json"):
                            continue
                        listed.append(
                            {
                                "path": fpath,
                                "rel": rel,
                                "dir": top,
                                "name": name,
                                "size_bytes": len(content),
                                "mtime_ns": 1_700_000_000_000_000_000 + len(content),
                            }
                        )
                    meta["exit_code"] = 0
                    return httpx.Response(200, content=_docker_frame(1, json.dumps(listed).encode("utf-8")))

            # 3. 普通用户命令
            cmd_str = cmd_list[-1] if cmd_list else ""
            if "write_auto_output" in cmd_str:
                self.workspace_files.setdefault(cid, {})["/workspace/outputs/auto_report.txt"] = b"AUTO-STAGED-REPORT"
                self.workspace_files.setdefault(cid, {})["/workspace/work/draft.csv"] = b"a,b\n1,2\n"
                meta["exit_code"] = 0
                stream = _docker_frame(1, b"wrote auto_report.txt\n")
            elif "fail_cmd" in cmd_str:
                meta["exit_code"] = 2
                stream = _docker_frame(1, b"partial out\n") + _docker_frame(2, b"boom error\n")
            else:
                meta["exit_code"] = 0
                stream = _docker_frame(1, f"ran:{cmd_str}\n".encode()) + _docker_frame(2, b"warn:ok\n")
            return httpx.Response(200, content=stream)
        if method == "GET" and path.startswith("/exec/") and path.endswith("/json"):
            exec_id = path.split("/")[2]
            return httpx.Response(200, json={"ExitCode": self.execs[exec_id]["exit_code"]})
        return httpx.Response(404, json={"message": f"unhandled {method} {path}"})


def test_deepseek_asr_attachment_payload_only_passes_audio_base64(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """回归：deepseek_asr 使用 attachment_id 时不得附带 format 字段，且能通过 decode_audio 严格校验。"""
    from app.assistant.mcp_bridge import _prepare_attachment_payload, find_authorized_resolved_tool
    from app.capabilities.deepseek_asr import decode_audio
    from app.db import get_session_factory
    from app.models import Admin

    client.put(
        "/api/admin/assistant/settings",
        headers=auth_headers,
        json={"allow_deepseek_media": True},
    )
    conv_id = client.post("/api/admin/assistant/conversations", headers=auth_headers, json={}).json()["id"]
    wav_bytes = _make_wav_bytes()
    upload = client.post(
        "/api/admin/assistant/attachments",
        headers=auth_headers,
        files={"file": ("sample.wav", wav_bytes, "audio/wav")},
        data={"conversation_id": conv_id},
    )
    assert upload.status_code == 201, upload.text
    att_id = upload.json()["id"]

    db = get_session_factory()()
    try:
        admin = db.query(Admin).first()
        assert admin is not None
        entry = find_authorized_resolved_tool({"*"}, "deepseek_asr", db=db)
        assert entry is not None
        prepared = _prepare_attachment_payload(
            db,
            admin_id=int(admin.id),
            mcp_key_id=1,
            entry=entry,
            payload={"attachment_id": att_id, "format": "wav"},
        )
        assert set(prepared.keys()) == {"audio_base64"}
        audio, fname, ctype = decode_audio(prepared)
        assert audio == wav_bytes
        assert fname == "speech.wav"
        assert ctype == "audio/wav"
    finally:
        db.close()


def test_sandbox_path_demux_and_tar_extract_guards() -> None:
    assert normalize_sandbox_path("") == "/workspace/work"
    assert normalize_sandbox_path("outputs/a.wav") == "/workspace/work/outputs/a.wav"
    assert normalize_sandbox_path("/workspace/outputs/../inputs/a.wav") == "/workspace/inputs/a.wav"
    with pytest.raises(SandboxError):
        normalize_sandbox_path("/etc/passwd")
    with pytest.raises(SandboxError):
        normalize_sandbox_path("/workspace/../../etc/shadow")

    stream = _docker_frame(1, b"hello ") + _docker_frame(2, b"err!") + _docker_frame(1, b"world")
    out, err, trunc = demux_docker_stream(stream)
    assert out == "hello world"
    assert err == "err!"
    assert trunc is False

    # 验证流式解包器在任意字节切片边界上都准确无误
    inc = _IncrementalDockerDemuxer(max_stdout_bytes=1024, max_stderr_bytes=1024)
    for i in range(0, len(stream), 3):
        inc.feed(stream[i : i + 3])
    assert bytes(inc.stdout) == b"hello world"
    assert bytes(inc.stderr) == b"err!"
    assert inc.truncated is False

    # 常规文件提取正常
    tar_ok = _make_tar_with_file("result.txt", b"ok-data")
    assert _extract_single_file_from_tar(tar_ok, max_bytes=1024) == ("result.txt", b"ok-data")

    # 符号链接必须拒绝
    sym_buf = io.BytesIO()
    with tarfile.open(fileobj=sym_buf, mode="w") as tf:
        sinfo = tarfile.TarInfo(name="evil")
        sinfo.type = tarfile.SYMTYPE
        sinfo.linkname = "/etc/passwd"
        tf.addfile(sinfo)
    with pytest.raises(SandboxError, match="符号链接"):
        _extract_single_file_from_tar(sym_buf.getvalue(), max_bytes=1024)

    # 超出大小上限必须拒绝
    with pytest.raises(SandboxError, match="上限"):
        _extract_single_file_from_tar(tar_ok, max_bytes=3)


def test_sandbox_end_to_end_with_mocked_docker_api(
    client: TestClient, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.assistant import sandbox as sandbox_mod
    from app.assistant.tools import build_tool_defs, execute_tool
    from app.main import app

    monkeypatch.setenv("SANDBOX_DOCKER_URL", "http://docker-proxy:2375")
    monkeypatch.setenv("SANDBOX_IMAGE", "xapi-sandbox:latest")
    reset_settings()
    assert get_settings().sandbox_docker_url == "http://docker-proxy:2375"

    fake_docker = FakeDockerEngine(image_exists=True)
    mgr = SandboxManager()

    def _patched_client(*, timeout: float = 30.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="http://docker-proxy:2375",
            transport=httpx.MockTransport(fake_docker.handler),
            timeout=timeout,
        )

    monkeypatch.setattr(mgr, "_client", _patched_client)
    monkeypatch.setattr(sandbox_mod, "sandbox_manager", mgr)
    monkeypatch.setattr("app.assistant.tools.sandbox_manager", mgr)
    monkeypatch.setattr("app.assistant.agent.sandbox_manager", mgr)
    monkeypatch.setattr("app.routers.admin_assistant.sandbox_manager", mgr)

    # 1. 默认未开启 allow_sandbox 时，/sandbox/status 显示 reachable=True 但 ready=False
    st0 = client.get("/api/admin/assistant/sandbox/status", headers=auth_headers)
    assert st0.status_code == 200, st0.text
    assert st0.json()["reachable"] is True
    assert st0.json()["image_ready"] is True
    assert st0.json()["ready"] is False

    # 2. 管理员开启沙箱（默认免审批、断网）
    put_resp = client.put(
        "/api/admin/assistant/settings",
        headers=auth_headers,
        json={"allow_sandbox": True, "sandbox_allow_network": False, "sandbox_require_approval": False},
    )
    assert put_resp.status_code == 200, put_resp.text
    assert put_resp.json()["allow_sandbox"] is True
    assert put_resp.json()["sandbox_configured"] is True

    st1 = client.get("/api/admin/assistant/sandbox/status", headers=auth_headers).json()
    assert st1["ready"] is True
    assert st1["docker_version"] == "27.3.1"

    # 工具列表动态暴露 sandbox_exec / sandbox_export
    tool_names = [item["function"]["name"] for item in build_tool_defs(sandbox_enabled=True)]
    assert "sandbox_exec" in tool_names and "sandbox_export" in tool_names
    tool_names_off = [item["function"]["name"] for item in build_tool_defs(sandbox_enabled=False)]
    assert "sandbox_exec" not in tool_names_off

    # 3. 准备会话 + 附件 + 两个 Skill（仅披露其中一个）
    conv_id = client.post("/api/admin/assistant/conversations", headers=auth_headers, json={}).json()["id"]
    upload = client.post(
        "/api/admin/assistant/attachments",
        headers=auth_headers,
        files={"file": ("voice.mp3", b"FAKE-MP3-DATA", "audio/mpeg")},
        data={"conversation_id": conv_id},
    )
    assert upload.status_code == 201

    def _upload_skill(slug: str, body: str) -> str:
        md = f"---\nname: {slug}\ndescription: test\n---\n\n{body}\n".encode()
        resp = client.post(
            "/api/admin/skills/upload",
            headers=auth_headers,
            files=[("files", (f"{slug}/SKILL.md", md, "text/markdown"))],
            data={"category": "测试"},
        )
        assert resp.status_code in (200, 201), resp.text
        return resp.json()["items"][0]["slug"]

    allowed_slug = _upload_skill("allowed-skill", "USE THIS")
    secret_slug = _upload_skill("secret-skill", "DO NOT EXPOSE")

    # 4. 执行 sandbox_exec（只传入 allowed_slug）—— 全程不碰 PUT /archive，ReadonlyRootfs=True 一次通过
    exec_out = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conv_id,
            tool_call_id="call_sbx_1",
            name="sandbox_exec",
            arguments={"command": "ls -la /workspace/inputs", "workdir": "/workspace/work"},
            allowed_skill_slugs={allowed_slug},
        )
    )
    assert exec_out["ok"] is True, exec_out
    assert exec_out["result"]["exit_code"] == 0
    assert "ran:ls -la /workspace/inputs" in exec_out["result"]["stdout"]
    assert "warn:ok" in exec_out["result"]["stderr"]

    # 校验容器强隔离配置（且 WorkingDir 为 /workspace 挂载点本身）
    assert len(fake_docker.containers) == 1
    cid, cinfo = next(iter(fake_docker.containers.items()))
    host_cfg = cinfo["body"]["HostConfig"]
    assert host_cfg["ReadonlyRootfs"] is True
    assert host_cfg["AutoRemove"] is True
    assert host_cfg["CapDrop"] == ["ALL"]
    assert "no-new-privileges:true" in host_cfg["SecurityOpt"]
    assert host_cfg["NetworkMode"] == "none"
    assert cinfo["body"]["User"] == "1000:1000"
    assert cinfo["body"]["WorkingDir"] == "/workspace"
    assert cinfo["body"]["Labels"][SANDBOX_LABEL_KEY] == SANDBOX_LABEL_VALUE
    assert "Binds" not in host_cfg

    # 校验容器内工作区文件：附件同步了，allowed_slug 同步了，secret_slug 未泄露！
    synced_files = fake_docker.workspace_files[cid]
    assert synced_files["/workspace/inputs/voice.mp3"] == b"FAKE-MP3-DATA"
    assert "/workspace/inputs/_manifest.json" in synced_files
    assert f"/workspace/skills/{allowed_slug}/SKILL.md" in synced_files
    assert not any(secret_slug in p for p in synced_files)

    # 4b. 验证大文件分块同步路径（强制缩小批次上限以触发分块写入 + 解压）
    monkeypatch.setattr(sandbox_mod, "_ENV_CHUNK_CHARS", 128)
    monkeypatch.setattr(sandbox_mod, "_ENV_CHUNKS_PER_EXEC", 2)
    big_payload = bytes(range(256)) * 16  # 4 KiB 不可压缩数据
    big_up = client.post(
        "/api/admin/assistant/attachments",
        headers=auth_headers,
        files={"file": ("big.bin", big_payload, "application/octet-stream")},
        data={"conversation_id": conv_id},
    )
    assert big_up.status_code == 201
    big_exec = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conv_id,
            tool_call_id="call_sbx_big",
            name="sandbox_exec",
            arguments={"command": "ls -la /workspace/inputs/big.bin"},
            allowed_skill_slugs={allowed_slug},
        )
    )
    assert big_exec["ok"] is True, big_exec
    assert fake_docker.workspace_files[cid]["/workspace/inputs/big.bin"] == big_payload

    # 5. 非零退出码时保留 stdout/stderr 给模型排查
    fail_out = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conv_id,
            tool_call_id="call_sbx_fail",
            name="sandbox_exec",
            arguments={"command": "fail_cmd"},
        )
    )
    assert fail_out["ok"] is False
    assert fail_out["result"]["exit_code"] == 2
    assert "boom error" in fail_out["result"]["stderr"]

    # 6. sandbox_export 通过 exec 流式导出容器内 tmpfs 产出为会话附件，并拦截符号链接
    wav_bytes = _make_wav_bytes()
    fake_docker.workspace_files[cid]["/workspace/outputs/speech.wav"] = wav_bytes
    fake_docker.workspace_symlinks[cid].add("/workspace/outputs/evil_link")

    sym_out = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conv_id,
            tool_call_id="call_sbx_sym",
            name="sandbox_export",
            arguments={"path": "/workspace/outputs/evil_link"},
        )
    )
    assert sym_out["ok"] is False
    assert "符号链接" in sym_out["error"]

    exp_out = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conv_id,
            tool_call_id="call_sbx_exp",
            name="sandbox_export",
            arguments={"path": "/workspace/outputs/speech.wav"},
        )
    )
    assert exp_out["ok"] is True, exp_out
    exported_att_id = exp_out["result"]["attachment_id"]
    signed_url = exp_out["result"]["download_url"]
    force_dl_url = exp_out["result"]["force_download_url"]
    assert "/api/admin/assistant/files/" in signed_url and "token=" in signed_url
    assert "download=1" in force_dl_url

    # 免 Authorization 头访问签名直链（模拟浏览器 <img>/<audio>/<a> 下载）
    anon_inline = client.get(signed_url)
    assert anon_inline.status_code == 200
    assert anon_inline.content == wav_bytes
    assert "inline;" in anon_inline.headers.get("content-disposition", "")

    anon_dl = client.get(force_dl_url)
    assert anon_dl.status_code == 200
    assert anon_dl.content == wav_bytes
    assert "attachment;" in anon_dl.headers.get("content-disposition", "")

    # 伪造令牌必须返回 401
    bad_tok = client.get(f"/api/admin/assistant/files/{exported_att_id}?token=bad.token.sig")
    assert bad_tok.status_code == 401

    # 兼容旧的 Bearer 认证接口
    dl = client.get(f"/api/admin/assistant/attachments/{exported_att_id}", headers=auth_headers)
    assert dl.status_code == 200
    assert dl.content == wav_bytes

    # 6b. 验证 /workspace/outputs/ 自动暂存 + 会话文件区/工作区直连 API
    auto_out = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conv_id,
            tool_call_id="call_sbx_auto",
            name="sandbox_exec",
            arguments={"command": "write_auto_output"},
            allowed_skill_slugs={allowed_slug},
        )
    )
    assert auto_out["ok"] is True, auto_out
    auto_artifacts = auto_out["result"].get("artifacts") or []
    assert any(a["filename"] == "auto_report.txt" for a in auto_artifacts)
    auto_url = next(a["force_download_url"] for a in auto_artifacts if a["filename"] == "auto_report.txt")
    assert client.get(auto_url).content == b"AUTO-STAGED-REPORT"

    # 再次执行相同命令不重复暂存未变更的文件
    auto_out_2 = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conv_id,
            tool_call_id="call_sbx_auto_2",
            name="sandbox_exec",
            arguments={"command": "echo noop"},
            allowed_skill_slugs={allowed_slug},
        )
    )
    assert auto_out_2["ok"] is True
    assert not auto_out_2["result"].get("artifacts")

    # 会话文件与工作区列表接口
    files_resp = client.get(f"/api/admin/assistant/conversations/{conv_id}/files", headers=auth_headers)
    assert files_resp.status_code == 200, files_resp.text
    files_data = files_resp.json()
    assert files_data["workspace"]["running"] is True
    ws_paths = {f["path"] for f in files_data["workspace"]["files"]}
    assert "/workspace/outputs/auto_report.txt" in ws_paths
    assert "/workspace/work/draft.csv" in ws_paths
    staged_names = {s["filename"] for s in files_data["staged"]}
    assert {"voice.mp3", "speech.wav", "auto_report.txt"} <= staged_names

    # 直接从工作区取出 /workspace/work/draft.csv 到暂存区并免头下载
    ws_exp = client.post(
        f"/api/admin/assistant/conversations/{conv_id}/sandbox/export",
        headers=auth_headers,
        json={"path": "/workspace/work/draft.csv"},
    )
    assert ws_exp.status_code == 200, ws_exp.text
    assert client.get(ws_exp.json()["force_download_url"]).content == b"a,b\n1,2\n"

    # 7. 开启「执行命令前需人工审批」后，sandbox_exec 生成审批单
    client.put(
        "/api/admin/assistant/settings",
        headers=auth_headers,
        json={"sandbox_require_approval": True},
    )
    appr_out = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conv_id,
            tool_call_id="call_sbx_appr",
            name="sandbox_exec",
            arguments={"command": "echo hi", "reason": "打印问候"},
        )
    )
    assert appr_out["kind"] == "approval"
    assert appr_out["approval"]["api_id"] == "SANDBOX exec"

    # 8. 无 assistant:sandbox 权限的角色无法调用沙箱与重置接口
    role = client.post(
        "/api/admin/roles",
        headers=auth_headers,
        json={"name": "助手无沙箱", "permissions": ["assistant:view"]},
    ).json()
    client.post(
        "/api/admin/users",
        headers=auth_headers,
        json={"username": "no-sbx-user", "password": "user-pass-123", "role_id": role["id"]},
    )
    user_token = client.post(
        "/api/admin/login", json={"username": "no-sbx-user", "password": "user-pass-123"}
    ).json()["token"]
    denied_reset = client.post(
        f"/api/admin/assistant/conversations/{conv_id}/sandbox/reset",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert denied_reset.status_code == 403
    denied_tool = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"assistant:view"},
            admin_id=1,
            conversation_id=conv_id,
            tool_call_id="call_denied",
            name="sandbox_exec",
            arguments={"command": "id"},
        )
    )
    assert denied_tool["ok"] is False
    assert "assistant:sandbox" in denied_tool["error"]

    # 9. 生命周期管理：设置过期时间、续期、权限拦截、立即结束容器 & 孤儿清理
    assert files_data["workspace"]["remaining_seconds"] > 0
    assert files_data["workspace"]["expires_at"] is not None

    # 设置自定义过期时间（30 分钟 = 1800s）
    ttl_resp = client.patch(
        f"/api/admin/assistant/conversations/{conv_id}/sandbox",
        headers=auth_headers,
        json={"ttl_seconds": 1800},
    )
    assert ttl_resp.status_code == 200, ttl_resp.text
    assert ttl_resp.json()["ttl_seconds"] == 1800
    assert 1790 <= ttl_resp.json()["remaining_seconds"] <= 1805

    # 续期 +15 分钟（900s）
    ext_resp = client.patch(
        f"/api/admin/assistant/conversations/{conv_id}/sandbox",
        headers=auth_headers,
        json={"extend_seconds": 900},
    )
    assert ext_resp.status_code == 200, ext_resp.text
    assert ext_resp.json()["remaining_seconds"] >= 2680

    # 超范围参数返回 422
    bad_ttl = client.patch(
        f"/api/admin/assistant/conversations/{conv_id}/sandbox",
        headers=auth_headers,
        json={"ttl_seconds": 10},
    )
    assert bad_ttl.status_code == 422

    # 无 assistant:sandbox 权限不能续期或结束容器
    assert (
        client.patch(
            f"/api/admin/assistant/conversations/{conv_id}/sandbox",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"extend_seconds": 600},
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/admin/assistant/conversations/{conv_id}/sandbox",
            headers={"Authorization": f"Bearer {user_token}"},
        ).status_code
        == 403
    )

    # 立即结束容器（DELETE /sandbox），确认容器已销毁且暂存区文件仍可读
    stop_resp = client.delete(
        f"/api/admin/assistant/conversations/{conv_id}/sandbox",
        headers=auth_headers,
    )
    assert stop_resp.status_code == 200, stop_resp.text
    assert stop_resp.json()["stopped"] is True
    assert stop_resp.json()["was_running"] is True
    assert cid in fake_docker.deleted_ids

    # 容器结束后再次续期返回 404，但暂存区签名文件依然可下载
    after_stop_patch = client.patch(
        f"/api/admin/assistant/conversations/{conv_id}/sandbox",
        headers=auth_headers,
        json={"extend_seconds": 600},
    )
    assert after_stop_patch.status_code == 404
    assert client.get(force_dl_url).content == wav_bytes

    fake_docker.containers["orphan_1"] = {
        "name": "xapi-sbx-orphan",
        "body": {"Labels": {SANDBOX_LABEL_KEY: SANDBOX_LABEL_VALUE}},
        "running": True,
    }
    cleaned = asyncio.run(mgr.cleanup_orphans())
    assert cleaned == 1
    assert "orphan_1" in fake_docker.deleted_ids
    reset_settings()
