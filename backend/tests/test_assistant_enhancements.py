from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient


class FakeStream:
    def __init__(self, chunks: list[dict[str, Any]], delay: float = 0.0) -> None:
        self._chunks = chunks
        self._index = 0
        self._delay = delay

    def __aiter__(self) -> FakeStream:
        return self

    async def __anext__(self) -> dict[str, Any]:
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw.split("\n\n"):
        event = ""
        data = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        if event and data:
            events.append((event, json.loads(data)))
    return events


def _tool_call_chunk(call_id: str, name: str, arguments: str, index: int = 0) -> dict[str, Any]:
    return {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": call_id,
                            "function": {"name": name, "arguments": arguments},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ]
    }


def _text_chunks(text: str) -> list[dict[str, Any]]:
    return [
        {"choices": [{"delta": {"content": text}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18}},
    ]


def _setup_assistant(client: TestClient, auth: dict[str, str], **settings_overrides: Any) -> tuple[int, str]:
    account = client.post(
        "/api/admin/accounts",
        headers=auth,
        json={
            "name": "增强测试账号",
            "provider": "openai_generic",
            "api_key": "sk-test-enhancements",
            "base_url": "https://example.com/v1",
        },
    ).json()
    resp = client.put(
        "/api/admin/assistant/settings",
        headers=auth,
        json={
            "enabled": True,
            "account_id": account["id"],
            "model": "gpt-4o",
            "system_prompt": "你是测试助手。",
            **settings_overrides,
        },
    )
    assert resp.status_code == 200, resp.text
    conv = client.post("/api/admin/assistant/conversations", headers=auth, json={}).json()
    return account["id"], conv["id"]


def _register_external_service(
    client: TestClient,
    auth: dict[str, str],
    *,
    name: str = "DemoSDK",
    tools: list[dict[str, Any]],
) -> tuple[str, str, dict[str, str], str]:
    service_id = client.post("/api/admin/mcp/external-services", headers=auth, json={"name": name}).json()["id"]
    cred = client.post(
        f"/api/admin/mcp/external-services/{service_id}/credentials",
        headers=auth,
        json={"name": "test", "days": 30},
    ).json()
    instance = str(uuid4())
    manifest = {
        "protocol_version": "external-mcp/v1",
        "instance_id": instance,
        "version": "1.0.0",
        "description": "测试外部 SDK 服务",
        "tools": tools,
    }
    reg = client.post(
        "/v1/external-mcp/instances",
        headers={"Authorization": "Bearer " + cred["token"]},
        json=manifest,
    )
    assert reg.status_code == 201, reg.text
    lease = reg.json()
    worker_headers = {"Authorization": "Bearer " + lease["lease_token"]}
    return service_id, f"ext_{service_id}", worker_headers, instance


def test_external_sdk_discovery_toggle_and_capability_index(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    service_id, cid, _worker_headers, _instance = _register_external_service(
        client,
        auth_headers,
        name="媒体处理SDK",
        tools=[
            {
                "name": "inspect",
                "description": "检查媒体元数据",
                "input_schema": {"type": "object", "properties": {"note": {"type": "string"}}},
                "side_effects": False,
            },
            {
                "name": "transcode",
                "description": "转码视频文件",
                "input_schema": {"type": "object", "properties": {"preset": {"type": "string"}}},
                "side_effects": True,
                "timeout_seconds": 300,
                "input_files": [{"field": "video", "required": True, "accept": ["video/*"]}],
            },
        ],
    )

    from app.assistant.mcp_bridge import capability_index_lines, search_tools

    # 默认开启外部 SDK 对助手可见
    found = search_tools({"*"}, "媒体", capability=cid, include_schema=True)
    names = {item["tool"] for item in found}
    assert f"{cid}_inspect" in names
    assert f"{cid}_transcode" in names
    inspect_item = next(item for item in found if item["tool"] == f"{cid}_inspect")
    transcode_item = next(item for item in found if item["tool"] == f"{cid}_transcode")
    assert inspect_item["access"] == "read"
    assert transcode_item["access"] == "approval"
    assert transcode_item["timeout_seconds"] == 315
    assert "input_schema" in transcode_item  # include_schema=True & <=3 results

    index_text = capability_index_lines({"*"})
    assert "[外部SDK·在线]" in index_text
    assert cid in index_text

    # 单服务关闭 allow_assistant 后立即对助手不可见
    patch = client.patch(
        f"/api/admin/mcp/external-services/{service_id}",
        headers=auth_headers,
        json={"allow_assistant": False},
    )
    assert patch.status_code == 200
    assert patch.json()["allow_assistant"] is False
    assert search_tools({"*"}, "媒体", capability=cid) == []

    # 重新打开后恢复可见
    client.patch(
        f"/api/admin/mcp/external-services/{service_id}",
        headers=auth_headers,
        json={"allow_assistant": True},
    )
    assert len(search_tools({"*"}, "媒体", capability=cid)) == 2

    # 全局关闭 allow_external_mcp 后也不可见
    client.put("/api/admin/assistant/settings", headers=auth_headers, json={"allow_external_mcp": False})
    assert search_tools({"*"}, "媒体", capability=cid) == []


def test_external_sdk_invoke_with_attachment_progress_and_artifact(
    client: TestClient, auth_headers: dict[str, str], monkeypatch
) -> None:
    _account_id, conversation_id = _setup_assistant(client, auth_headers, allow_external_mcp=True)
    _service_id, cid, _worker_headers, _instance = _register_external_service(
        client,
        auth_headers,
        name="音频转换",
        tools=[
            {
                "name": "analyze",
                "description": "分析上传文件并返回产物",
                "input_schema": {"type": "object", "properties": {"mode": {"type": "string"}}},
                "side_effects": False,
                "input_files": [{"field": "doc", "required": True, "accept": ["text/plain"]}],
            }
        ],
    )

    # 上传附件到助手附件池
    upload = client.post(
        "/api/admin/assistant/attachments",
        headers=auth_headers,
        data={"conversation_id": conversation_id},
        files={"file": ("hello.txt", b"hello world content", "text/plain")},
    )
    assert upload.status_code == 201, upload.text
    att_id = upload.json()["id"]

    # 下载附件验证
    dl = client.get(f"/api/admin/assistant/attachments/{att_id}", headers=auth_headers)
    assert dl.status_code == 200
    assert dl.content == b"hello world content"

    captured_invoke: dict[str, Any] = {}

    async def fake_external_invoke(
        capability_id: str,
        operation: str,
        arguments: dict[str, Any],
        *,
        mcp_key_id: int | None = None,
        prebound_inputs: Any = None,
        call_id: str | None = None,
        on_progress: Any = None,
    ):
        from app.config import get_settings
        from app.services.external_mcp_artifacts import ArtifactResult

        captured_invoke["capability_id"] = capability_id
        captured_invoke["operation"] = operation
        captured_invoke["arguments"] = arguments
        if on_progress is not None:
            await on_progress({"progress": 50, "total": 100, "message": "处理中 50%"})
        base = get_settings().app_base_url.rstrip("/")
        return ArtifactResult(
            {"ok": True, "summary": "done"},
            [
                {
                    "artifact_id": "a" * 32,
                    "filename": "output.txt",
                    "content_type": "text/plain",
                    "size_bytes": 12,
                    "download_url": f"{base}/v1/external-mcp/artifacts/aaaa/download?token=t",
                    "expires_at": "2027-01-01T00:00:00+00:00",
                }
            ],
        )

    from app.assistant import agent
    from app.services import external_mcp

    monkeypatch.setattr(external_mcp, "invoke", fake_external_invoke)

    calls = {"count": 0}

    async def fake_call_chat(account, messages, model, stream, extra, api_key):
        calls["count"] += 1
        if calls["count"] == 1:
            return FakeStream(
                [
                    _tool_call_chunk(
                        "call_ext",
                        "mcp_call",
                        json.dumps(
                            {
                                "tool_name": f"{cid}_analyze",
                                "arguments": {"mode": "fast", "input_files": {"doc": att_id}},
                            }
                        ),
                    )
                ]
            )
        return FakeStream(_text_chunks("外部 SDK 处理完成。"))

    monkeypatch.setattr(agent, "call_chat", fake_call_chat)

    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conversation_id}/messages",
        headers={**auth_headers, "Origin": "https://public.example.com"},
        json={"content": "帮我分析附件", "attachment_ids": [att_id], "page": {"path": "/"}},
    ) as resp:
        assert resp.status_code == 200, resp.text
        events = _parse_sse("".join(resp.iter_text()))

    # 1. attachment_id 已被零 Base64 转绑为新的 ExternalMcpInputFile file_id
    assert captured_invoke["capability_id"] == cid
    assert captured_invoke["operation"] == "analyze"
    bound_file_id = captured_invoke["arguments"]["input_files"]["doc"]
    assert isinstance(bound_file_id, str) and len(bound_file_id) == 32 and bound_file_id != att_id

    # 2. 进度事件成功透传到 SSE
    progress_events = [data for name, data in events if name == "tool_progress"]
    assert any("50%" in ev.get("message", "") for ev in progress_events)

    # 3. ArtifactResult 被正确展开且链接已改写为公网 Origin，同时登记为会话可接力附件
    tool_res = next(data for name, data in events if name == "tool_result")
    assert tool_res["ok"] is True
    artifacts = tool_res["result"]["artifacts"]
    assert len(artifacts) == 1
    assert artifacts[0]["download_url"].startswith("https://public.example.com/")
    assert artifacts[0]["attachment_id"]


def test_deepseek_capability_toggles(client: TestClient, auth_headers: dict[str, str]) -> None:
    from app.assistant.mcp_bridge import capability_permits

    # 默认关闭
    assert capability_permits({"*"}, "deepseek_web") is False
    assert capability_permits({"*"}, "deepseek_ocr") is False

    # 在设置中开启后即授权
    resp = client.put(
        "/api/admin/assistant/settings",
        headers=auth_headers,
        json={"allow_deepseek_web": True, "allow_deepseek_media": True},
    )
    assert resp.status_code == 200
    assert capability_permits({"*"}, "deepseek_web") is True
    assert capability_permits({"*"}, "deepseek_ocr") is True
    assert capability_permits({"*"}, "deepseek_tts") is True
    # 仍受 RBAC 权限约束
    assert capability_permits({"logs:view"}, "deepseek_web") is False


def test_read_only_post_whitelist_and_output_store(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    from app.assistant.api_catalog import get_operation
    from app.assistant.tools import execute_tool, llm_result
    from app.main import app

    op = get_operation(app, "POST /api/admin/mcp/knowledge/bases/{kb_id}/search")
    assert op is not None
    assert op.read_only is True

    # 超长工具输出自动暂存，可通过 read_output 分页与 grep 检索
    big_text = "\n".join(f"line-{i}: payload value {i}" for i in range(600))
    rendered = llm_result({"text": big_text}, admin_id=1, conversation_id="conv1", tool_name="big_tool")
    assert "out_" in rendered
    start = rendered.index("out_")
    output_id = rendered[start : start + 20]

    page_res = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id="conv1",
            tool_call_id="c1",
            name="read_output",
            arguments={"output_id": output_id, "offset": 0, "limit": 500},
        )
    )
    assert page_res["ok"] is True
    assert page_res["result"]["has_more"] is True

    grep_res = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id="conv1",
            tool_call_id="c2",
            name="read_output",
            arguments={"output_id": output_id, "grep": "line-555"},
        )
    )
    assert grep_res["ok"] is True
    assert grep_res["result"]["match_count"] == 1
    assert "line-555" in grep_res["result"]["matches"][0]["text"]


def test_background_run_manager_reconnect_and_cancel(
    client: TestClient, auth_headers: dict[str, str], monkeypatch
) -> None:
    _account_id, conversation_id = _setup_assistant(client, auth_headers)

    from app.assistant import agent

    async def slow_chat(account, messages, model, stream, extra, api_key):
        return FakeStream(_text_chunks("恢复现场成功！"), delay=0.02)

    monkeypatch.setattr(agent, "call_chat", slow_chat)

    # 启动运行并读完整流，然后测试断线重连 replay 接口能回放最近一次运行事件
    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conversation_id}/messages",
        headers=auth_headers,
        json={"content": "测试恢复现场"},
    ) as resp:
        assert resp.status_code == 200
        first_events = _parse_sse("".join(resp.iter_text()))
    assert any(name == "done" for name, _ in first_events)

    # 通过 /stream?after_seq=0 重连回放，可以拿到同一轮运行事件
    with client.stream(
        "GET",
        f"/api/admin/assistant/conversations/{conversation_id}/stream?after_seq=0",
        headers=auth_headers,
    ) as reconnect_resp:
        assert reconnect_resp.status_code == 200
        replayed = _parse_sse("".join(reconnect_resp.iter_text()))
    assert any(name == "text" and "恢复现场成功" in data.get("delta", "") for name, data in replayed)

    # 测试 cancel 接口对非运行会话返回 cancelled=False
    cancel_resp = client.post(
        f"/api/admin/assistant/conversations/{conversation_id}/cancel",
        headers=auth_headers,
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["cancelled"] is False


def test_parallel_read_only_tools_and_batch_approvals_and_presets(
    client: TestClient, auth_headers: dict[str, str], monkeypatch
) -> None:
    account_id, conversation_id = _setup_assistant(
        client,
        auth_headers,
        model_presets=[
            {"id": "fast", "label": "快速模式", "account_id": 1, "model": "gpt-4o-mini"},
        ],
    )
    # 修正 preset account_id 为刚创建的账号并验证 presets + 会话切换
    client.put(
        "/api/admin/assistant/settings",
        headers=auth_headers,
        json={
            "model_presets": [
                {"id": "fast", "label": "快速模式", "account_id": account_id, "model": "gpt-4o-mini"}
            ]
        },
    )
    presets = client.get("/api/admin/assistant/presets", headers=auth_headers).json()["items"]
    assert len(presets) == 2
    patched = client.patch(
        f"/api/admin/assistant/conversations/{conversation_id}",
        headers=auth_headers,
        json={"preset_id": "fast"},
    )
    assert patched.status_code == 200
    assert patched.json()["override_model"] == "gpt-4o-mini"

    from app.assistant import agent

    # 1. 并行只读工具调用
    calls = {"count": 0}

    async def parallel_chat(account, messages, model, stream, extra, api_key):
        calls["count"] += 1
        if calls["count"] == 1:
            return FakeStream(
                [
                    _tool_call_chunk("c_roles", "api_call", '{"api_id":"GET /api/admin/roles"}', index=0),
                    _tool_call_chunk("c_dash", "api_call", '{"api_id":"GET /api/admin/dashboard"}', index=1),
                ]
            )
        return FakeStream(_text_chunks("并行查询完毕。"))

    monkeypatch.setattr(agent, "call_chat", parallel_chat)
    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conversation_id}/messages",
        headers=auth_headers,
        json={"content": "查角色和概览"},
    ) as resp:
        events = _parse_sse("".join(resp.iter_text()))
    tool_results = [data for name, data in events if name == "tool_result"]
    assert len(tool_results) == 2
    assert all(item["ok"] for item in tool_results)

    # 2. 批量写操作审批
    calls2 = {"count": 0}

    async def batch_write_chat(account, messages, model, stream, extra, api_key):
        calls2["count"] += 1
        if calls2["count"] == 1:
            return FakeStream(
                [
                    _tool_call_chunk(
                        "w1",
                        "api_call",
                        '{"api_id":"POST /api/admin/roles","body":{"name":"批量角色A","permissions":["logs:view"]}}',
                        index=0,
                    ),
                    _tool_call_chunk(
                        "w2",
                        "api_call",
                        '{"api_id":"POST /api/admin/roles","body":{"name":"批量角色B","permissions":["logs:view"]}}',
                        index=1,
                    ),
                ]
            )
        return FakeStream(_text_chunks("两个角色都已创建。"))

    monkeypatch.setattr(agent, "call_chat", batch_write_chat)
    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conversation_id}/messages",
        headers=auth_headers,
        json={"content": "同时创建两个角色"},
    ) as resp:
        events2 = _parse_sse("".join(resp.iter_text()))
    approvals = [data["approval"] for name, data in events2 if name == "approval_required"]
    assert len(approvals) == 2
    assert all(a["high_risk"] is True for a in approvals)

    with client.stream(
        "POST",
        "/api/admin/assistant/approvals/batch-decision",
        headers=auth_headers,
        json={
            "conversation_id": conversation_id,
            "decisions": [
                {"approval_id": approvals[0]["id"], "decision": "approve"},
                {"approval_id": approvals[1]["id"], "decision": "approve"},
            ],
        },
    ) as batch_resp:
        assert batch_resp.status_code == 200, batch_resp.text
        batch_events = _parse_sse("".join(batch_resp.iter_text()))
    assert any(name == "invalidate" and "roles" in data.get("keys", []) for name, data in batch_events)
    roles = client.get("/api/admin/roles", headers=auth_headers).json()
    role_names = {r["name"] for r in roles}
    assert {"批量角色A", "批量角色B"} <= role_names

    # 3. 重新生成消息
    detail = client.get(f"/api/admin/assistant/conversations/{conversation_id}", headers=auth_headers).json()
    last_assistant_id = next(m["id"] for m in reversed(detail["messages"]) if m["role"] == "assistant")

    async def regen_chat(account, messages, model, stream, extra, api_key):
        return FakeStream(_text_chunks("重新生成后的回答。"))

    monkeypatch.setattr(agent, "call_chat", regen_chat)
    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conversation_id}/regenerate",
        headers=auth_headers,
        json={"message_id": last_assistant_id},
    ) as regen_resp:
        assert regen_resp.status_code == 200, regen_resp.text
        regen_events = _parse_sse("".join(regen_resp.iter_text()))
    assert any(name == "text" and "重新生成后的回答" in data.get("delta", "") for name, data in regen_events)


def test_user_controlled_on_demand_skill_disclosure(
    client: TestClient, auth_headers: dict[str, str], monkeypatch
) -> None:
    _account_id, conversation_id = _setup_assistant(client, auth_headers)

    # 上传两个站内 Skill：一个用于披露，一个保持隐藏
    for slug, name, desc, body in (
        ("deploy-guide", "deploy-guide 前端静态站点部署指南", "指导如何打包并部署前端站点", "# 部署步骤\n1. 执行 build\n2. 上传 dist"),
        ("internal-secret", "internal-secret 内部机密流程", "不应对普通会话暴露", "# 机密内容\nSECRET_TOKEN_XYZ"),
    ):
        md = f"---\nname: {name}\ndescription: {desc}\n---\n\n{body}\n".encode()
        up = client.post(
            "/api/admin/skills/upload",
            headers=auth_headers,
            files=[("files", (f"{slug}/SKILL.md", md, "text/markdown"))],
            data={"category": "部署"},
        )
        assert up.status_code == 200, up.text

    skills = client.get("/api/admin/skills", headers=auth_headers).json()["items"]
    deploy_slug = next(s["slug"] for s in skills if "部署" in s["name"])
    secret_slug = next(s["slug"] for s in skills if "机密" in s["name"])

    from app.assistant import agent

    captured: list[dict[str, Any]] = []

    async def capture_chat(account, messages, model, stream, extra, api_key):
        captured.append({"messages": messages, "tools": extra.get("tools") or []})
        return FakeStream(_text_chunks("收到。"))

    monkeypatch.setattr(agent, "call_chat", capture_chat)

    # 1. 默认未勾选任何 Skill：System Prompt 不包含任何 Skill，且不向 LLM 暴露 skill_read/skill_search 工具
    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conversation_id}/messages",
        headers=auth_headers,
        json={"content": "你好"},
    ) as resp:
        assert resp.status_code == 200
        _parse_sse("".join(resp.iter_text()))
    sys_prompt_0 = captured[-1]["messages"][0]["content"]
    tool_names_0 = {t["function"]["name"] for t in captured[-1]["tools"]}
    assert "当前服务器时间：" in sys_prompt_0
    assert "本会话已由用户按需披露的 Skills" not in sys_prompt_0
    assert "前端静态站点部署指南" not in sys_prompt_0
    assert "内部机密流程" not in sys_prompt_0
    assert "skill_read" not in tool_names_0
    assert "skill_search" not in tool_names_0

    # 2. 用户显式按需勾选披露 deploy_slug（不披露 secret_slug）
    patch = client.patch(
        f"/api/admin/assistant/conversations/{conversation_id}",
        headers=auth_headers,
        json={"enabled_skills": [deploy_slug]},
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["enabled_skills"] == [deploy_slug]

    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conversation_id}/messages",
        headers=auth_headers,
        json={"content": "帮我按规范部署站点"},
    ) as resp:
        assert resp.status_code == 200
        _parse_sse("".join(resp.iter_text()))
    sys_prompt_1 = captured[-1]["messages"][0]["content"]
    tool_names_1 = {t["function"]["name"] for t in captured[-1]["tools"]}
    assert "本会话已由用户按需披露的 Skills" in sys_prompt_1
    assert "前端静态站点部署指南" in sys_prompt_1
    assert "内部机密流程" not in sys_prompt_1
    assert "skill_read" in tool_names_1

    # 3. 校验 skill_read 与中文模糊搜索严格限制在白名单内
    from app.assistant.tools import execute_tool
    from app.main import app

    allowed = {deploy_slug}
    ok_search = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conversation_id,
            tool_call_id="s1",
            name="skill_search",
            arguments={"query": "部署站点"},
            allowed_skill_slugs=allowed,
        )
    )
    assert ok_search["ok"] is True
    assert [item["slug"] for item in ok_search["result"]["items"]] == [deploy_slug]

    ok_read = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conversation_id,
            tool_call_id="r1",
            name="skill_read",
            arguments={"slug": deploy_slug},
            allowed_skill_slugs=allowed,
        )
    )
    assert ok_read["ok"] is True
    assert "执行 build" in ok_read["result"]["content"]

    blocked_read = asyncio.run(
        execute_tool(
            app=app,
            token="unused",
            permissions={"*"},
            admin_id=1,
            conversation_id=conversation_id,
            tool_call_id="r2",
            name="skill_read",
            arguments={"slug": secret_slug},
            allowed_skill_slugs=allowed,
        )
    )
    assert blocked_read["ok"] is False
    assert "未在当前会话向助手披露" in blocked_read["error"]


def test_context_compaction_budget_and_loop_guard(
    client: TestClient, auth_headers: dict[str, str], monkeypatch
) -> None:
    _account_id, conversation_id = _setup_assistant(client, auth_headers)

    from app.assistant import agent
    from app.assistant.context import enforce_in_round_budget
    from app.assistant.store import append_message, load_llm_messages
    from app.db import get_session_factory

    # 1. 写入多轮历史消息并测试手动压缩接口
    db = get_session_factory()()
    try:
        for idx in range(5):
            append_message(db, conversation_id, "user", f"第 {idx + 1} 轮问题：检查任务 job_{idx}")
            append_message(db, conversation_id, "assistant", f"第 {idx + 1} 轮答复：job_{idx} 状态正常。")
        db.commit()
    finally:
        db.close()

    async def compact_chat(account, messages, model, stream, extra, api_key):
        return FakeStream(_text_chunks("核心摘要：已完成 job_0 至 job_2 检查，全部正常。"))

    monkeypatch.setattr("app.assistant.context.call_chat", compact_chat)

    compact_resp = client.post(
        f"/api/admin/assistant/conversations/{conversation_id}/compact",
        headers=auth_headers,
    )
    assert compact_resp.status_code == 200, compact_resp.text
    compact_data = compact_resp.json()
    assert compact_data["compacted"] is True
    assert compact_data["context"]["has_summary"] is True

    db = get_session_factory()()
    try:
        llm_msgs = load_llm_messages(db, conversation_id, 100, admin_id=1)
        assert "<conversation_summary>" in str(llm_msgs[0]["content"])
        assert "job_0 至 job_2" in str(llm_msgs[0]["content"])
        # 较早轮次已被压缩掉，保留最近 2 轮 user + assistant
        user_msgs = [m for m in llm_msgs[1:] if m["role"] == "user"]
        assert len(user_msgs) == 2
    finally:
        db.close()

    # 2. 单轮内 Token 预算保护自动折叠早期大工具输出
    huge = "x" * 20000 + " out_0123456789abcdef"
    in_round_msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "tool", "tool_call_id": "t1", "name": "api_call", "content": huge},
        {"role": "tool", "tool_call_id": "t2", "name": "api_call", "content": huge},
        {"role": "tool", "tool_call_id": "t3", "name": "api_call", "content": "recent-1"},
        {"role": "tool", "tool_call_id": "t4", "name": "api_call", "content": "recent-2"},
    ]
    trimmed_msgs, _est, did_trim = enforce_in_round_budget(in_round_msgs, context_window=8192)
    assert did_trim is True
    assert "单轮预算保护" in trimmed_msgs[1]["content"]
    assert "out_0123456789abcdef" in trimmed_msgs[1]["content"]
    assert trimmed_msgs[3]["content"] == "recent-1"

    # 3. 工具重复失败死循环硬保护
    loop_round = {"count": 0}

    async def looping_chat(account, messages, model, stream, extra, api_key):
        loop_round["count"] += 1
        if loop_round["count"] <= 3:
            return FakeStream(
                [
                    _tool_call_chunk(
                        f"bad_{loop_round['count']}",
                        "api_call",
                        '{"api_id":"GET /api/admin/nonexistent"}',
                    )
                ]
            )
        return FakeStream(_text_chunks("已停止重复调用。"))

    monkeypatch.setattr(agent, "call_chat", looping_chat)
    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conversation_id}/messages",
        headers=auth_headers,
        json={"content": "触发重复失败测试"},
    ) as resp:
        events = _parse_sse("".join(resp.iter_text()))
    tool_results = [data for name, data in events if name == "tool_result"]
    assert len(tool_results) == 3
    assert "已阻止重复调用" in tool_results[2]["error"]


def test_execution_mode_auto_vs_approval(
    client: TestClient, auth_headers: dict[str, str], monkeypatch
) -> None:
    account_id, conv_approval = _setup_assistant(client, auth_headers)

    # 1. 全局默认应为 approval，且校验非法值
    settings = client.get("/api/admin/assistant/settings", headers=auth_headers).json()
    assert settings["default_execution_mode"] == "approval"

    bad = client.put(
        "/api/admin/assistant/settings",
        headers=auth_headers,
        json={"default_execution_mode": "yolo"},
    )
    assert bad.status_code == 400

    # 2. 审批模式下：写操作 api_call 暂停并生成审批卡片
    from app.assistant import agent

    async def write_key_chat(account, messages, model, stream, extra, api_key):
        # 第一轮发起写接口调用，若拿到工具结果则总结返回
        has_tool_result = any(m.get("role") == "tool" for m in messages)
        if not has_tool_result:
            return FakeStream(
                [
                    _tool_call_chunk(
                        "call_create_key",
                        "api_call",
                        json.dumps(
                            {
                                "api_id": "POST /api/admin/keys",
                                "body": {
                                    "name": "assistant-mode-test-key",
                                    "account_id": account_id,
                                },
                                "reason": "创建测试 API Key",
                            }
                        ),
                    )
                ]
            )
        return FakeStream(_text_chunks("已自动创建测试 Key。"))

    monkeypatch.setattr(agent, "call_chat", write_key_chat)

    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conv_approval}/messages",
        headers=auth_headers,
        json={"content": "帮我创建一个测试 key"},
    ) as resp:
        assert resp.status_code == 200, resp.text
        approval_events = _parse_sse("".join(resp.iter_text()))

    assert any(name == "approval_required" for name, _ in approval_events)
    done_approval = next(data for name, data in approval_events if name == "done")
    assert done_approval["awaiting_approval"] is True

    # 3. Auto 模式下：同类写操作免审批直接执行并触发 invalidate
    conv_auto_resp = client.post(
        "/api/admin/assistant/conversations",
        headers=auth_headers,
        json={"title": "Auto 测试", "execution_mode": "auto"},
    )
    assert conv_auto_resp.status_code == 201, conv_auto_resp.text
    conv_auto = conv_auto_resp.json()["id"]
    assert conv_auto_resp.json()["execution_mode"] == "auto"

    with client.stream(
        "POST",
        f"/api/admin/assistant/conversations/{conv_auto}/messages",
        headers=auth_headers,
        json={"content": "直接帮我创建一个测试 key"},
    ) as resp:
        assert resp.status_code == 200, resp.text
        auto_events = _parse_sse("".join(resp.iter_text()))

    assert not any(name == "approval_required" for name, _ in auto_events)
    tool_res = next(data for name, data in auto_events if name == "tool_result")
    assert tool_res["ok"] is True
    assert tool_res["name"] == "api_call"
    inv_events = [data for name, data in auto_events if name == "invalidate"]
    assert any("keys" in (ev.get("keys") or []) for ev in inv_events)
    done_auto = next(data for name, data in auto_events if name == "done")
    assert done_auto["awaiting_approval"] is False

    # 4. 支持在会话中随时 PATCH 切回审批模式，以及更新全局默认模式
    patched = client.patch(
        f"/api/admin/assistant/conversations/{conv_auto}",
        headers=auth_headers,
        json={"execution_mode": "approval"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["execution_mode"] == "approval"

    detail = client.get(
        f"/api/admin/assistant/conversations/{conv_auto}", headers=auth_headers
    ).json()
    assert detail["execution_mode"] == "approval"

    updated_settings = client.put(
        "/api/admin/assistant/settings",
        headers=auth_headers,
        json={"default_execution_mode": "auto"},
    )
    assert updated_settings.status_code == 200
    assert updated_settings.json()["default_execution_mode"] == "auto"


