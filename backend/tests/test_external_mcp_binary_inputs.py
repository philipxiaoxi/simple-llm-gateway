"""Unit and edge-case tests for external MCP binary input uploads and SDK helpers."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from app.clock import utcnow
from app.config import get_settings
from app.models import ExternalMcpInputFile
from app.services import external_mcp as ext
from app.services import external_mcp_artifacts as files

ADMIN = "/api/admin/mcp/external-services"
WORKER = "/v1/external-mcp/instances"


def _load_python_sdk(name: str = "worker_sdk_unit"):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[2] / "sdk/python/external_mcp.py")
    assert spec is not None and spec.loader is not None
    sdk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sdk)
    return sdk


# ---------------------------------------------------------------------------
# 1. Pure unit tests: filename sanitization, MIME normalization & matching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("demo.mp4", "demo.mp4"),
        ("../../etc/passwd", "passwd"),
        (r"C:\Users\alice\video\clip.mov", "clip.mov"),
        ("%E6%BC%94%E7%A4%BA%E8%A7%86%E9%A2%91.mp4", "演示视频.mp4"),
        ("bad\x00name\nline.wav", "badnameline.wav"),
        (".", "upload.bin"),
        ("..", "upload.bin"),
        ("   ", "upload.bin"),
        (None, "upload.bin"),
    ],
)
def test_sanitize_filename(raw, expected):
    assert files.sanitize_filename(raw) == expected


def test_sanitize_filename_truncates_long_names():
    result = files.sanitize_filename("a" * 250 + ".mp4")
    assert len(result) == 200


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("video/mp4", "video/mp4"),
        ("Video/MP4; charset=utf-8", "video/mp4"),
        ("AUDIO/MPEG", "audio/mpeg"),
        ("not-a-mime", "application/octet-stream"),
        ("", "application/octet-stream"),
        (None, "application/octet-stream"),
    ],
)
def test_normalize_content_type(raw, expected):
    assert files.normalize_content_type(raw) == expected


def test_mime_matches():
    assert files.mime_matches("video/mp4", [])
    assert files.mime_matches("video/mp4", ["*/*"])
    assert files.mime_matches("video/mp4", ["video/*"])
    assert files.mime_matches("audio/mpeg; charset=binary", ["video/*", "audio/mpeg"])
    assert not files.mime_matches("text/plain", ["video/*", "audio/*"])
    assert not files.mime_matches("audio/wav", ["audio/mpeg"])


# ---------------------------------------------------------------------------
# 2. Pure unit tests: manifest validation, digest backwards compat & schema
# ---------------------------------------------------------------------------


def test_manifest_digest_backwards_compatibility():
    reg = ext.Registration(
        protocol_version="external-mcp/v1",
        instance_id=uuid4(),
        version="1.0.0",
        tools=[
            ext.Tool(
                name="echo",
                description="Echo text",
                input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
            )
        ],
    )
    encoded = ext.validate_manifest(reg)
    parsed = json.loads(encoded)
    assert "input_files" not in parsed["tools"][0]


def test_manifest_rejects_invalid_input_files_declarations():
    base_tool = {
        "name": "convert",
        "description": "Convert media",
        "input_schema": {"type": "object", "properties": {"lang": {"type": "string"}}},
    }

    # Duplicate field names
    with pytest.raises(HTTPException) as exc:
        ext.validate_manifest(
            ext.Registration(
                protocol_version="external-mcp/v1",
                instance_id=uuid4(),
                version="1",
                tools=[{**base_tool, "input_files": [{"field": "video"}, {"field": "video"}]}],
            )
        )
    assert exc.value.status_code == 422

    # Reserved field names ("arguments", "input_files")
    for reserved in ("arguments", "input_files"):
        with pytest.raises(HTTPException) as exc:
            ext.validate_manifest(
                ext.Registration(
                    protocol_version="external-mcp/v1",
                    instance_id=uuid4(),
                    version="1",
                    tools=[{**base_tool, "input_files": [{"field": reserved}]}],
                )
            )
        assert exc.value.status_code == 422

    # Collision with input_schema.properties["input_files"]
    with pytest.raises(HTTPException) as exc:
        ext.validate_manifest(
            ext.Registration(
                protocol_version="external-mcp/v1",
                instance_id=uuid4(),
                version="1",
                tools=[
                    {
                        **base_tool,
                        "input_schema": {"type": "object", "properties": {"input_files": {"type": "object"}}},
                        "input_files": [{"field": "video"}],
                    }
                ],
            )
        )
    assert exc.value.status_code == 422

    # Per-field max_size_bytes exceeding gateway max
    with pytest.raises(HTTPException) as exc:
        ext.validate_manifest(
            ext.Registration(
                protocol_version="external-mcp/v1",
                instance_id=uuid4(),
                version="1",
                tools=[
                    {
                        **base_tool,
                        "input_files": [{"field": "video", "max_size_bytes": files.max_input_bytes() + 1}],
                    }
                ],
            )
        )
    assert exc.value.status_code == 422


def test_augment_tool_input_schema_variants():
    plain = {"name": "ping", "input_schema": {"type": "object", "properties": {"x": {"type": "string"}}}}
    assert ext.augment_tool_input_schema(plain, "ext_123") == plain["input_schema"]

    optional_multi = {
        "name": "batch",
        "input_schema": {"type": "object", "properties": {"note": {"type": "string"}}},
        "input_files": [
            {"field": "clips", "description": "音频片段", "required": False, "multiple": True, "accept": ["audio/*"]}
        ],
    }
    augmented = ext.augment_tool_input_schema(optional_multi, "ext_123")
    assert "input_files" not in augmented.get("required", [])
    clips_prop = augmented["properties"]["input_files"]["properties"]["clips"]
    assert clips_prop["type"] == "array" and clips_prop["items"] == {"type": "string"}
    assert "audio/*" in clips_prop["description"]


# ---------------------------------------------------------------------------
# 3. Gateway API edge-case unit tests (multipart, staged, isolation, quotas)
# ---------------------------------------------------------------------------


def _register_service(client, auth_headers, name: str, tools: list[dict]):
    service = client.post(ADMIN, headers=auth_headers, json={"name": name}).json()["id"]
    credential = client.post(f"{ADMIN}/{service}/credentials", headers=auth_headers, json={"name": "SDK"}).json()
    instance = str(uuid4())
    reg = client.post(
        WORKER,
        headers={"Authorization": "Bearer " + credential["token"]},
        json={"protocol_version": "external-mcp/v1", "instance_id": instance, "version": "1", "tools": tools},
    )
    assert reg.status_code == 201, reg.text
    worker_headers = {"Authorization": "Bearer " + reg.json()["lease_token"]}
    cap = f"ext_{service}"
    key = client.post("/api/admin/mcp/keys", headers=auth_headers, json={"name": name + " key", "capability_ids": [cap]}).json()
    consumer = {"Authorization": "Bearer " + key["key"], "Accept": "application/json, text/event-stream"}
    return service, cap, f"{WORKER}/{instance}", worker_headers, consumer, credential["id"]


def test_multipart_coercion_arguments_multi_files_and_validation(client, auth_headers):
    tools = [
        {
            "name": "process",
            "description": "处理多音频与参数",
            "input_schema": {
                "type": "object",
                "properties": {
                    "lang": {"type": "string"},
                    "channels": {"type": "integer"},
                    "gain": {"type": "number"},
                    "denoise": {"type": "boolean"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "additionalProperties": False,
            },
            "input_files": [
                {"field": "tracks", "required": True, "multiple": True, "accept": ["audio/*"], "max_size_bytes": 16},
                {"field": "cover", "required": False, "multiple": False, "accept": ["image/*"]},
            ],
            "timeout_seconds": 30,
        }
    ]
    _, cap, root, worker_headers, consumer, _ = _register_service(client, auth_headers, "Audio Mix", tools)
    url = f"/v1/capabilities/{cap}/process"

    # Reject duplicate parameter provided in both arguments JSON and scalar field
    dup = client.post(
        url,
        headers=consumer,
        data={"arguments": json.dumps({"lang": "zh"}), "lang": "en"},
        files=[("tracks", ("a.mp3", b"1234", "audio/mpeg"))],
    )
    assert dup.status_code == 422

    # Reject invalid integer / boolean coercion
    bad_int = client.post(
        url,
        headers=consumer,
        data={"channels": "not-an-int"},
        files=[("tracks", ("a.mp3", b"1234", "audio/mpeg"))],
    )
    assert bad_int.status_code == 422
    bad_bool = client.post(
        url,
        headers=consumer,
        data={"denoise": "maybe"},
        files=[("tracks", ("a.mp3", b"1234", "audio/mpeg"))],
    )
    assert bad_bool.status_code == 422

    # Reject >1 file on single-file field (cover)
    too_many_single = client.post(
        url,
        headers=consumer,
        files=[
            ("tracks", ("a.mp3", b"1234", "audio/mpeg")),
            ("cover", ("c1.png", b"\x89PNG", "image/png")),
            ("cover", ("c2.png", b"\x89PNG", "image/png")),
        ],
    )
    assert too_many_single.status_code == 422

    # Reject empty (0-byte) file
    empty_file = client.post(url, headers=consumer, files=[("tracks", ("empty.mp3", b"", "audio/mpeg"))])
    assert empty_file.status_code == 422

    # Reject per-field max_size_bytes overflow (> 16 bytes) and verify no orphan disk files left behind
    before_files = set((get_settings().data_dir / "external_mcp_inputs").glob("*")) if (get_settings().data_dir / "external_mcp_inputs").exists() else set()
    oversize = client.post(url, headers=consumer, files=[("tracks", ("big.mp3", b"x" * 17, "audio/mpeg"))])
    assert oversize.status_code == 413
    after_files = set((get_settings().data_dir / "external_mcp_inputs").glob("*")) if (get_settings().data_dir / "external_mcp_inputs").exists() else set()
    assert after_files == before_files

    # Valid call: multiple tracks + arguments JSON + scalar typed fields
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            lambda: client.post(
                url,
                headers=consumer,
                data={
                    "arguments": json.dumps({"lang": "zh"}),
                    "channels": "2",
                    "gain": "1.5",
                    "denoise": "true",
                    "tags": '["podcast","clean"]',
                },
                files=[
                    ("tracks", ("t1.mp3", b"audio-1", "audio/mpeg")),
                    ("tracks", ("t2.wav", b"audio-2", "audio/wav")),
                    ("cover", ("cover.png", b"\x89PNG\r\n", "image/png")),
                ],
            )
        )
        call = client.post(root + "/claims?wait=4", headers=worker_headers).json()
        assert call["arguments"] == {"lang": "zh", "channels": 2, "gain": 1.5, "denoise": True, "tags": ["podcast", "clean"]}
        assert len(call["inputs"]) == 3
        assert [i["field"] for i in call["inputs"]] == ["tracks", "tracks", "cover"]
        for item, expected in zip(call["inputs"], [b"audio-1", b"audio-2", b"\x89PNG\r\n"], strict=True):
            dl = client.get("/v1/external-mcp" + item["download_path"], headers={**worker_headers, "X-Dispatch-Id": call["dispatch_id"]})
            assert dl.status_code == 200 and dl.content == expected
        assert client.put(
            f"{root}/calls/{call['call_id']}/result",
            headers=worker_headers,
            json={"dispatch_id": call["dispatch_id"], "ok": True, "result": {"count": len(call["inputs"])}},
        ).status_code == 204
        resp = fut.result(timeout=5)
        assert resp.status_code == 200 and resp.json() == {"count": 3}


def test_staged_upload_boundaries_cross_service_isolation_and_expiry(client, auth_headers, monkeypatch):
    media_tool = [
        {
            "name": "run",
            "description": "Run media",
            "input_schema": {"type": "object", "additionalProperties": False},
            "input_files": [{"field": "video", "required": True, "accept": ["video/*"]}],
        }
    ]
    json_tool = [
        {"name": "echo", "description": "Plain echo", "input_schema": {"type": "object", "additionalProperties": False}}
    ]
    _, cap_a, _, _, consumer_a, _ = _register_service(client, auth_headers, "Video A", media_tool)
    _, cap_b, _, _, _, _ = _register_service(client, auth_headers, "Video B", media_tool)
    _, cap_json, _, _, consumer_json, _ = _register_service(client, auth_headers, "Plain JSON", json_tool)

    # Built-in capability rejects /input-files -> 404
    builtin_key = client.post("/api/admin/mcp/keys", headers=auth_headers, json={"name": "KB", "capability_ids": ["knowledge", cap_a, cap_b]}).json()
    multi_consumer = {"Authorization": "Bearer " + builtin_key["key"]}
    assert client.post("/v1/capabilities/knowledge/input-files", headers=multi_consumer, content=b"abc").status_code == 404

    # External service with no input_files tools rejects /input-files -> 422
    assert client.post(f"/v1/capabilities/{cap_json}/input-files", headers=consumer_json, content=b"abc").status_code == 422

    # Unauthorized MCP key -> 403
    assert client.post(f"/v1/capabilities/{cap_b}/input-files", headers=consumer_a, content=b"abc").status_code == 403

    # Empty upload -> 422
    assert client.post(f"/v1/capabilities/{cap_a}/input-files", headers=multi_consumer, content=b"").status_code == 422

    # Multipart staged upload with explicit filename & content_type overrides
    up = client.post(
        f"/v1/capabilities/{cap_a}/input-files",
        headers=multi_consumer,
        data={"filename": "lecture.mp4", "content_type": "video/mp4"},
        files={"file": ("raw.bin", b"mp4-bytes", "application/octet-stream")},
    )
    assert up.status_code == 201, up.text
    file_id = up.json()["file_id"]
    assert up.json()["filename"] == "lecture.mp4" and up.json()["content_type"] == "video/mp4"

    # Cross-service isolation: file uploaded for cap_a cannot be referenced by cap_b even with same MCP key!
    assert client.post(
        f"/v1/capabilities/{cap_b}/run", headers=multi_consumer, json={"input_files": {"video": file_id}}
    ).status_code == 404

    # Inline base64 exceeding max_inline_input_bytes -> 413; invalid base64 -> 422
    monkeypatch.setattr(get_settings(), "external_mcp_max_inline_input_bytes", 16)
    assert client.post(
        f"/v1/capabilities/{cap_a}/run",
        headers=multi_consumer,
        json={"input_files": {"video": {"filename": "a.mp4", "content_type": "video/mp4", "content_base64": base64.b64encode(b"x" * 20).decode()}}},
    ).status_code == 413
    assert client.post(
        f"/v1/capabilities/{cap_a}/run",
        headers=multi_consumer,
        json={"input_files": {"video": {"filename": "a.mp4", "content_type": "video/mp4", "content_base64": "!!!not-base64!!!"}}},
    ).status_code == 422

    # Quota exceeded -> 429
    monkeypatch.setattr(files, "storage_quota_bytes", lambda: 12)
    assert client.post(
        f"/v1/capabilities/{cap_a}/input-files",
        headers={**multi_consumer, "Content-Type": "video/mp4"},
        content=b"0123456789abcd",
    ).status_code == 429

    # Expiry cleanup removes DB row and disk file
    with ext.write_session() as db:
        row = db.get(ExternalMcpInputFile, file_id)
        assert row is not None
        row.expires_at = utcnow() - timedelta(seconds=1)
    assert client.post(
        f"/v1/capabilities/{cap_a}/run", headers=multi_consumer, json={"input_files": {"video": file_id}}
    ).status_code == 404
    with ext.write_session() as db:
        files.cleanup_expired(db, utcnow())
    assert not files.input_file_path(file_id).exists()


def test_cancelled_call_cleans_up_inline_input_files(client, auth_headers):
    tools = [
        {
            "name": "analyze",
            "description": "Analyze video",
            "input_schema": {"type": "object", "additionalProperties": False},
            "input_files": [{"field": "video", "required": True, "accept": ["video/*"]}],
            "timeout_seconds": 10,
        }
    ]
    service, cap, root, worker_headers, consumer, cred_id = _register_service(client, auth_headers, "Cancel Test", tools)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            lambda: client.post(
                f"/v1/capabilities/{cap}/analyze",
                headers=consumer,
                files={"video": ("clip.mp4", b"video-data", "video/mp4")},
            )
        )
        call = client.post(root + "/claims?wait=4", headers=worker_headers).json()
        file_id = call["inputs"][0]["file_id"]
        assert files.input_file_path(file_id).is_file()
        # Revoking credential cancels active calls and removes inline input files immediately.
        assert client.delete(f"{ADMIN}/{service}/credentials/{cred_id}", headers=auth_headers).status_code == 204
        resp = fut.result(timeout=5)
        assert resp.status_code == 503
        assert not files.input_file_path(file_id).exists()


# ---------------------------------------------------------------------------
# 4. Python SDK unit tests: stream_input, read_input_bytes, custom dest, sync
# ---------------------------------------------------------------------------


def test_python_sdk_helpers_custom_dest_and_sync_compat(client, auth_headers, monkeypatch, tmp_path):
    from app.routers import external_mcp as routes

    sdk = _load_python_sdk("worker_sdk_helpers")
    monkeypatch.setattr(routes.ext, "HEARTBEAT_SECONDS", 10)
    monkeypatch.setattr(get_settings(), "app_base_url", "http://127.0.0.1:8000")

    service = client.post(ADMIN, headers=auth_headers, json={"name": "SDK Helpers"}).json()["id"]
    credential = client.post(f"{ADMIN}/{service}/credentials", headers=auth_headers, json={"name": "SDK"}).json()
    worker = sdk.Worker("http://127.0.0.1:8000", credential["token"])

    # Calling input helpers outside an active tool handler raises RuntimeError.
    with pytest.raises(RuntimeError):
        worker.input_files()
    with pytest.raises(RuntimeError):
        worker.input_file("media")

    persisted_dest = tmp_path / "kept" / "saved.mp3"

    @worker.tool(
        "save_audio",
        "Read and persist audio",
        {"type": "object", "additionalProperties": False},
        input_files=[{"field": "audio", "required": True, "accept": ["audio/*"]}],
        timeout_seconds=10,
    )
    async def save_audio() -> dict:
        audio = worker.input_file("audio")
        assert audio is not None
        as_bytes = await worker.read_input_bytes(audio.file_id)
        saved = await worker.download_input(audio, dest=persisted_dest)
        assert saved == persisted_dest
        return {"len": len(as_bytes), "match": saved.read_bytes() == as_bytes}

    @worker.tool(
        "sync_echo",
        "Backwards-compatible sync tool",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    )
    def sync_echo(text: str) -> dict:
        return {"echo": text}

    registered_event = asyncio.Event()

    async def transport(req):
        path = req.url.raw_path.decode()
        if path.endswith("/claims"):
            path += "?wait=0"
            await asyncio.sleep(0.02)
        response = await asyncio.to_thread(client.request, req.method, path, headers=dict(req.headers), content=await req.aread())
        if path == WORKER and response.is_success:
            registered_event.set()
        return httpx.Response(response.status_code, content=response.content)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(sdk.httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs))

    async def run():
        task = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(registered_event.wait(), 6)
            cid = f"ext_{service}"
            key = (await asyncio.to_thread(
                client.post, "/api/admin/mcp/keys", headers=auth_headers, json={"name": "Helpers key", "capability_ids": [cid]}
            )).json()["key"]
            audio_payload = b"ID3\x04\x00sample-audio-bytes"
            r1 = await asyncio.to_thread(
                client.post,
                f"/v1/capabilities/{cid}/save_audio",
                headers={"Authorization": "Bearer " + key},
                files={"audio": ("sample.mp3", audio_payload, "audio/mpeg")},
            )
            assert r1.status_code == 200, r1.text
            assert r1.json() == {"len": len(audio_payload), "match": True}
            # Explicit dest path MUST remain on disk after handler returns (for async background jobs).
            assert persisted_dest.is_file() and persisted_dest.read_bytes() == audio_payload

            r2 = await asyncio.to_thread(
                client.post,
                f"/v1/capabilities/{cid}/sync_echo",
                headers={"Authorization": "Bearer " + key},
                json={"text": "compat-ok"},
            )
            assert r2.status_code == 200 and r2.json() == {"echo": "compat-ok"}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. Production feedback improvements: 1 GiB limits, AI-friendly input_files,
#    artifact sha256 dedup, progress notifications, and SDK keep-alive resilience
# ---------------------------------------------------------------------------


def test_unified_1gib_limits_and_catalog_guidance(client, auth_headers):
    assert files.max_input_bytes() == 1024 * 1024 * 1024
    assert files.max_artifact_bytes() == 1024 * 1024 * 1024
    assert files.storage_quota_bytes() == 10 * 1024 * 1024 * 1024

    tools = [
        {
            "name": "separate",
            "description": "人声分离",
            "input_schema": {"type": "object", "properties": {"stems": {"type": "integer"}}, "additionalProperties": False},
            "input_files": [{"field": "audio", "description": "音频文件", "required": True, "accept": ["audio/*"]}],
            "example": {"stems": 2},
            "timeout_seconds": 180,
        }
    ]
    _, cap, _, _, _, _ = _register_service(client, auth_headers, "Demucs GPU", tools)
    key = client.post("/api/admin/mcp/keys", headers=auth_headers, json={"name": "GPU key", "capability_ids": [cap]}).json()
    docs = client.get(f"/api/admin/mcp/keys/{key['id']}/integration", headers=auth_headers).json()["capabilities"]
    entry = next(row for row in docs if row["capability_id"] == cap)
    ep = next(item for item in entry["integration"]["rest_endpoints"] if item["path"].endswith("/separate"))
    assert ep["file_fields"] == ["audio"]
    assert ep["example_body"] == {"stems": 2, "input_files": {"audio": "<file_id>"}}
    assert any("1 GiB" in note for note in entry["integration"]["notes"])
    assert any("195" in note or "读超时" in note for note in entry["integration"]["notes"])


def test_ai_friendly_input_files_normalization_and_actionable_errors(client, auth_headers):
    single_tool = [
        {
            "name": "separate",
            "description": "人声分离",
            "input_schema": {"type": "object", "properties": {"mode": {"type": "string"}}, "additionalProperties": False},
            "input_files": [{"field": "audio", "required": True, "accept": ["audio/*"]}],
            "timeout_seconds": 30,
        }
    ]
    multi_tool = [
        {
            "name": "dub",
            "description": "视频配音",
            "input_schema": {"type": "object", "additionalProperties": False},
            "input_files": [
                {"field": "video", "required": True, "accept": ["video/*"]},
                {"field": "subtitle", "required": False, "accept": ["text/*"]},
            ],
        }
    ]
    _, cap, root, worker_headers, consumer, _ = _register_service(client, auth_headers, "Single Field", single_tool)
    _, multi_cap, _, _, multi_consumer, _ = _register_service(client, auth_headers, "Multi Field", multi_tool)

    # Pre-upload response includes copy-pasteable `usage` with exact tool field name.
    up = client.post(
        f"/v1/capabilities/{cap}/input-files",
        headers={**consumer, "Content-Type": "audio/mpeg", "X-Filename": "song.mp3"},
        content=b"ID3-audio-payload",
    )
    assert up.status_code == 201, up.text
    up_json = up.json()
    fid = up_json["file_id"]
    assert up_json["usage"] == {"separate": {"input_files": {"audio": fid}}}

    # All common unambiguous AI call patterns on a single-file tool succeed seamlessly!
    ai_variants = [
        {"mode": "v1", "input_files": {"file_id": fid}},
        {"mode": "v2", "input_files": {"file": fid}},
        {"mode": "v3", "input_files": fid},
        {"mode": "v4", "input_files": {"audio": up_json}},
        {"mode": "v5", "audio": fid},
        {"mode": "v6", "file_id": fid},
        {
            "mode": "v7",
            "input_files": {
                "audio": {
                    "filename": "uri.mp3",
                    "content_base64": "data:audio/mpeg;base64,\n" + base64.b64encode(b"ID3-uri").decode() + "\n",
                }
            },
        },
    ]
    for variant in ai_variants:
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(lambda v=variant: client.post(f"/v1/capabilities/{cap}/separate", headers=consumer, json=v))
            call = client.post(root + "/claims?wait=4", headers=worker_headers).json()
            assert call["arguments"] == {"mode": variant["mode"]}
            assert len(call["inputs"]) == 1 and call["inputs"][0]["field"] == "audio"
            assert client.put(
                f"{root}/calls/{call['call_id']}/result",
                headers=worker_headers,
                json={"dispatch_id": call["dispatch_id"], "ok": True, "result": {"ok": True}},
            ).status_code == 204
            assert fut.result(timeout=5).status_code == 200

    # REST multipart "-F file=@..." alias works on single-file-field tool ("audio").
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            lambda: client.post(
                f"/v1/capabilities/{cap}/separate",
                headers=consumer,
                files={"file": ("song.mp3", b"ID3-alias", "audio/mpeg")},
            )
        )
        call = client.post(root + "/claims?wait=4", headers=worker_headers).json()
        assert call["inputs"][0]["field"] == "audio"
        assert client.put(
            f"{root}/calls/{call['call_id']}/result",
            headers=worker_headers,
            json={"dispatch_id": call["dispatch_id"], "ok": True, "result": {"ok": True}},
        ).status_code == 204
        assert fut.result(timeout=5).status_code == 200

    # Multi-file tool refuses guessing and returns actionable error with allowed field names and example!
    bad = client.post(
        f"/v1/capabilities/{multi_cap}/dub",
        headers=multi_consumer,
        json={"input_files": {"file_id": fid}},
    )
    assert bad.status_code == 422
    msg = bad.json()["error"]["message"]
    assert "video" in msg and "subtitle" in msg and "input_files" in msg


def test_artifact_sha256_dedup_reuse_and_refcounted_cleanup(client, auth_headers, monkeypatch):
    import hashlib

    monkeypatch.setattr(get_settings(), "app_base_url", "https://testserver")
    tool = [{"name": "render", "description": "Render audio", "input_schema": {"type": "object"}}]
    _, cap_a, root_a, worker_a, consumer_a, _ = _register_service(client, auth_headers, "Audio A", tool)
    _, cap_b, root_b, worker_b, consumer_b, _ = _register_service(client, auth_headers, "Audio B", tool)

    wav = b"RIFF\x24\x00\x00\x00WAVEfmt-dedup-test-bytes"
    digest = hashlib.sha256(wav).hexdigest()

    # 1) First upload with wrong sha256 is rejected with 422 invalid_artifact_checksum
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(lambda: client.post(f"/v1/capabilities/{cap_a}/render", headers=consumer_a, json={}))
        call = client.post(root_a + "/claims?wait=4", headers=worker_a).json()
        slot_bad = client.post(
            f"{root_a}/calls/{call['call_id']}/artifacts",
            headers=worker_a,
            json={"dispatch_id": call["dispatch_id"], "filename": "out.wav", "content_type": "audio/wav", "size_bytes": len(wav), "sha256": "0" * 64},
        ).json()
        assert not slot_bad.get("reused")
        assert client.put(slot_bad["upload_url"], content=wav, headers={"Authorization": "Bearer " + slot_bad["upload_token"]}).status_code == 422

        # Now upload with matching sha256
        slot1 = client.post(
            f"{root_a}/calls/{call['call_id']}/artifacts",
            headers=worker_a,
            json={"dispatch_id": call["dispatch_id"], "filename": "out.wav", "content_type": "audio/wav", "size_bytes": len(wav), "sha256": digest},
        ).json()
        assert not slot1.get("reused")
        assert client.put(slot1["upload_url"], content=wav, headers={"Authorization": "Bearer " + slot1["upload_token"]}).status_code == 204
        assert client.put(
            f"{root_a}/calls/{call['call_id']}/result",
            headers=worker_a,
            json={"dispatch_id": call["dispatch_id"], "ok": True, "result": {}, "artifact_ids": [slot1["artifact_id"]]},
        ).status_code == 204
        r1 = fut.result(timeout=5)
        assert r1.status_code == 200
        dl1 = r1.json()["artifacts"][0]["download_url"]
        assert client.get(dl1).content == wav

    with ext.write_session() as db:
        used_after_first = files.total_storage_used(db)
        assert used_after_first >= len(wav)

    # 2) Second call on SAME service with same sha256 reuses blob without PUT and without double-charging quota!
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(lambda: client.post(f"/v1/capabilities/{cap_a}/render", headers=consumer_a, json={}))
        call2 = client.post(root_a + "/claims?wait=4", headers=worker_a).json()
        slot2 = client.post(
            f"{root_a}/calls/{call2['call_id']}/artifacts",
            headers=worker_a,
            json={"dispatch_id": call2["dispatch_id"], "filename": "copy.wav", "content_type": "audio/wav", "size_bytes": len(wav), "sha256": digest},
        ).json()
        assert slot2["reused"] is True and slot2["upload_url"] is None and slot2["upload_token"] is None
        assert client.put(
            f"{root_a}/calls/{call2['call_id']}/result",
            headers=worker_a,
            json={"dispatch_id": call2["dispatch_id"], "ok": True, "result": {}, "artifact_ids": [slot2["artifact_id"]]},
        ).status_code == 204
        r2 = fut.result(timeout=5)
        assert r2.status_code == 200
        dl2 = r2.json()["artifacts"][0]["download_url"]
        assert client.get(dl2).content == wav

    with ext.write_session() as db:
        assert files.total_storage_used(db) == used_after_first

    # 3) Different service B MUST NOT reuse service A's blob
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(lambda: client.post(f"/v1/capabilities/{cap_b}/render", headers=consumer_b, json={}))
        call_b = client.post(root_b + "/claims?wait=4", headers=worker_b).json()
        slot_b = client.post(
            f"{root_b}/calls/{call_b['call_id']}/artifacts",
            headers=worker_b,
            json={"dispatch_id": call_b["dispatch_id"], "filename": "other.wav", "content_type": "audio/wav", "size_bytes": len(wav), "sha256": digest},
        ).json()
        assert not slot_b.get("reused") and slot_b["upload_url"] is not None
        assert client.put(
            f"{root_b}/calls/{call_b['call_id']}/result",
            headers=worker_b,
            json={"dispatch_id": call_b["dispatch_id"], "ok": True, "result": {}},
        ).status_code == 204
        assert fut.result(timeout=5).status_code == 200

    # 4) Ref-counted cleanup: expiring artifact 1 keeps shared blob alive for artifact 2; expiring both deletes blob!
    from app.models import ExternalMcpArtifact

    with ext.write_session() as db:
        a1 = db.get(ExternalMcpArtifact, slot1["artifact_id"])
        assert a1 is not None
        a1.expires_at = utcnow() - timedelta(seconds=1)
    with ext.write_session() as db:
        files.cleanup_expired(db, utcnow())
    assert files.file_path(slot1["artifact_id"]).is_file()
    assert client.get(dl2).content == wav

    with ext.write_session() as db:
        a2 = db.get(ExternalMcpArtifact, slot2["artifact_id"])
        assert a2 is not None
        a2.expires_at = utcnow() - timedelta(seconds=1)
    with ext.write_session() as db:
        files.cleanup_expired(db, utcnow())
    assert not files.file_path(slot1["artifact_id"]).exists()


def test_progress_reporting_and_python_sdk_keepalive_resilience(client, auth_headers, monkeypatch):
    from app.routers import external_mcp as routes

    sdk = _load_python_sdk("worker_sdk_resilience")
    monkeypatch.setattr(routes.ext, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(get_settings(), "app_base_url", "http://127.0.0.1:8000")

    service = client.post(ADMIN, headers=auth_headers, json={"name": "GPU Resilient"}).json()["id"]
    credential = client.post(f"{ADMIN}/{service}/credentials", headers=auth_headers, json={"name": "SDK"}).json()
    worker = sdk.Worker("http://127.0.0.1:8000", credential["token"])

    @worker.tool("slow_gpu", "Slow GPU task", {"type": "object"}, timeout_seconds=15)
    async def slow_gpu() -> dict:
        await worker.report_progress(0.3, total=1.0, message="loading model")
        await asyncio.sleep(0.25)  # Spans multiple heartbeats, including simulated RemoteProtocolError!
        await worker.upload_bytes(b"gpu-output-bytes", filename="stems.wav", content_type="audio/wav")
        await worker.report_progress(1.0, total=1.0, message="done")
        return {"status": "ok"}

    registered_event = asyncio.Event()
    lease_faults_injected = 0
    put_uploads = 0

    async def transport(req):
        nonlocal lease_faults_injected, put_uploads
        path = req.url.raw_path.decode()
        if path.endswith("/lease") and req.method == "PUT" and lease_faults_injected < 2:
            lease_faults_injected += 1
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if path.endswith("/claims"):
            path += "?wait=0"
            await asyncio.sleep(0.02)
        if req.method == "PUT" and path.endswith("/upload"):
            put_uploads += 1
        response = await asyncio.to_thread(client.request, req.method, path, headers=dict(req.headers), content=await req.aread())
        if path == WORKER and response.is_success:
            registered_event.set()
        return httpx.Response(response.status_code, content=response.content)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(sdk.httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs))

    async def run():
        task = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(registered_event.wait(), 6)
            cid = f"ext_{service}"
            progress_events: list[dict] = []

            async def on_progress(info: dict):
                progress_events.append(info)

            # First call: heartbeat hits transient RemoteProtocolError twice, but active GPU job finishes cleanly!
            res1 = await ext.invoke(cid, "slow_gpu", {}, on_progress=on_progress)
            assert dict(res1) == {"status": "ok"}
            assert lease_faults_injected >= 1
            assert put_uploads == 1
            assert any(evt.get("progress") in (0.3, 1.0) for evt in progress_events)

            # Second call: identical output bytes hit sha256 dedup -> zero additional PUT uploads!
            res2 = await ext.invoke(cid, "slow_gpu", {})
            assert dict(res2) == {"status": "ok"}
            assert put_uploads == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
