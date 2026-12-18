from __future__ import annotations

import asyncio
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
    """内存模拟 Docker Engine REST API，验证沙箱的容器配置、Archive 同步、Exec 与清理。"""

    def __init__(self, *, image_exists: bool = True) -> None:
        self.image_exists = image_exists
        self.containers: dict[str, dict[str, Any]] = {}
        self.uploaded_archives: dict[str, list[dict[str, bytes]]] = {}
        self.exportable_files: dict[str, bytes] = {}
        self.execs: dict[str, dict[str, Any]] = {}
        self.deleted_ids: list[str] = []
        self._seq = 0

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
            self.uploaded_archives[cid] = []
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
            cid = path.split("/")[2]
            extracted: dict[str, bytes] = {}
            with tarfile.open(fileobj=io.BytesIO(request.content), mode="r:*") as tf:
                for member in tf.getmembers():
                    if member.isfile():
                        fobj = tf.extractfile(member)
                        if fobj is not None:
                            extracted[member.name] = fobj.read()
            self.uploaded_archives.setdefault(cid, []).append(extracted)
            return httpx.Response(200)
        if method == "GET" and path.startswith("/containers/") and path.endswith("/archive"):
            target_path = (qs.get("path") or [""])[0]
            if target_path not in self.exportable_files:
                return httpx.Response(404, json={"message": "Could not find the file"})
            raw = self.exportable_files[target_path]
            fname = target_path.rsplit("/", 1)[-1]
            return httpx.Response(200, content=_make_tar_with_file(fname, raw))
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
            cmd_list = meta["body"].get("Cmd") or []
            cmd_str = cmd_list[-1] if cmd_list else ""
            if "fail_cmd" in cmd_str:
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
    att_id = upload.json()["id"]

    # 上传两个 Skill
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

    # 4. 执行 sandbox_exec（只传入 allowed_slug）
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
    assert exec_out["ok"] is True
    assert exec_out["result"]["exit_code"] == 0
    assert "ran:ls -la /workspace/inputs" in exec_out["result"]["stdout"]
    assert "warn:ok" in exec_out["result"]["stderr"]

    # 校验容器强隔离配置
    assert len(fake_docker.containers) == 1
    cid, cinfo = next(iter(fake_docker.containers.items()))
    host_cfg = cinfo["body"]["HostConfig"]
    assert host_cfg["ReadonlyRootfs"] is True
    assert host_cfg["AutoRemove"] is True
    assert host_cfg["CapDrop"] == ["ALL"]
    assert "no-new-privileges:true" in host_cfg["SecurityOpt"]
    assert host_cfg["NetworkMode"] == "none"
    assert cinfo["body"]["User"] == "1000:1000"
    assert cinfo["body"]["Labels"][SANDBOX_LABEL_KEY] == SANDBOX_LABEL_VALUE
    assert "Binds" not in host_cfg

    # 校验 Archive 同步：附件同步了，allowed_slug 同步了，secret_slug 未泄露！
    all_synced_paths: set[str] = set()
    for batch in fake_docker.uploaded_archives[cid]:
        all_synced_paths.update(batch.keys())
    assert "inputs/voice.mp3" in all_synced_paths
    assert "inputs/_manifest.json" in all_synced_paths
    assert f"skills/{allowed_slug}/SKILL.md" in all_synced_paths
    assert not any(secret_slug in p for p in all_synced_paths)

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

    # 6. sandbox_export 导出容器产出为会话附件，可下载
    wav_bytes = _make_wav_bytes()
    fake_docker.exportable_files["/workspace/outputs/speech.wav"] = wav_bytes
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
    assert exp_out["ok"] is True
    exported_att_id = exp_out["result"]["attachment_id"]
    dl = client.get(f"/api/admin/assistant/attachments/{exported_att_id}", headers=auth_headers)
    assert dl.status_code == 200
    assert dl.content == wav_bytes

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

    # 9. 重置会话沙箱销毁容器 & 孤儿清理
    reset_resp = client.post(
        f"/api/admin/assistant/conversations/{conv_id}/sandbox/reset",
        headers=auth_headers,
    )
    assert reset_resp.status_code == 200
    assert reset_resp.json()["was_running"] is True
    assert cid in fake_docker.deleted_ids

    # 模拟残留孤儿容器并验证 cleanup_orphans
    fake_docker.containers["orphan_1"] = {
        "name": "xapi-sbx-orphan",
        "body": {"Labels": {SANDBOX_LABEL_KEY: SANDBOX_LABEL_VALUE}},
        "running": True,
    }
    cleaned = asyncio.run(mgr.cleanup_orphans())
    assert cleaned == 1
    assert "orphan_1" in fake_docker.deleted_ids
    reset_settings()
