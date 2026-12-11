from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.providers.antigravity_protocol import (
    StreamAggregator,
    StreamTranslator,
    build_envelope,
    build_generation_config,
    openai_messages_to_gemini,
    parse_response,
    requires_stream_for_non_stream,
    to_gemini_request,
    to_gemini_tools,
)

TEST_CLIENT_ID = "test-client-id.apps.googleusercontent.com"
TEST_CLIENT_SECRET = "test-client-secret"


def test_messages_to_gemini_keeps_tool_roundtrip() -> None:
    messages = [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "北京天气"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "weather", "arguments": "{\"city\": \"北京\"}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "{\"temp\": 21}"},
        {"role": "user", "content": "谢谢"},
    ]
    contents, system = openai_messages_to_gemini(messages)
    assert system == {"role": "user", "parts": [{"text": "你是助手"}]}
    assert contents[0] == {"role": "user", "parts": [{"text": "北京天气"}]}
    model_parts = contents[1]["parts"]
    assert contents[1]["role"] == "model"
    assert model_parts[0]["functionCall"] == {"name": "weather", "args": {"city": "北京"}, "id": "call_1"}
    # Antigravity 的多轮工具续接只认这个占位签名，不依赖进程内缓存
    assert model_parts[0]["thoughtSignature"] == "skip_thought_signature_validator"
    # 工具结果与随后的 user 文本合并成同一条 user，避免 Gemini 拒绝连续同角色
    assert contents[2]["role"] == "user"
    response_part = contents[2]["parts"][0]["functionResponse"]
    assert response_part["name"] == "weather"
    assert response_part["id"] == "call_1"
    assert response_part["response"]["result"] == {"temp": 21}
    assert contents[2]["parts"][1] == {"text": "谢谢"}


def test_tool_id_is_sanitized_and_generated_when_missing() -> None:
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call/with space", "function": {"name": "f", "arguments": "{}"}}],
        },
        {"role": "user", "content": "继续"},
        {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "g", "arguments": "{}"}}]},
        {"role": "user", "content": "结束"},
    ]
    contents, _ = openai_messages_to_gemini(messages)
    assert contents[0]["role"] == "model"
    assert contents[0]["parts"][0]["functionCall"]["id"] == "call_with_space"
    assert contents[2]["parts"][0]["functionCall"]["id"].startswith("call_")


def test_tools_schema_is_cleaned() -> None:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "search",
                "description": "搜",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"q": {"type": "string", "additionalProperties": False}},
                    "required": ["q"],
                },
            },
        }
    ]
    payload = to_gemini_tools(tools)
    declaration = payload[0]["functionDeclarations"][0]
    assert declaration["name"] == "search"
    assert "additionalProperties" not in declaration["parameters"]
    assert "additionalProperties" not in declaration["parameters"]["properties"]["q"]


def test_generation_config_mapping() -> None:
    config = build_generation_config(
        {
            "temperature": 0.3,
            "top_p": 0.9,
            "max_tokens": 4096,
            "stop": ["\n\n", "END"],
            "response_format": {"type": "json_object"},
            "reasoning_effort": "high",
        },
        "gemini-3-pro",
    )
    # Antigravity 只有 Claude 系模型接受 maxOutputTokens
    assert "maxOutputTokens" not in config
    assert config["temperature"] == 0.3
    assert config["stopSequences"] == ["\n\n", "END"]
    assert config["responseMimeType"] == "application/json"
    # Google AI 的思考档位不接受客户端 reasoning_effort 覆盖
    assert config["thinkingConfig"] == {"includeThoughts": True}

    claude_config = build_generation_config({"max_tokens": 1024}, "claude-sonnet-4-5")
    assert claude_config["maxOutputTokens"] == 1024


def test_tiered_model_id_locks_thinking_level() -> None:
    """档位模型以 id 为准，客户端 reasoning_effort 不能覆盖。"""
    high = build_generation_config({"reasoning_effort": "low"}, "gemini-4-neon-high")
    assert high["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "high"}

    low = build_generation_config({"reasoning_effort": "high"}, "gemini-4-neon-low")
    assert low["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "low"}

    gemini3_high = build_generation_config({"reasoning_effort": "low"}, "gemini-3-pro-high")
    assert gemini3_high["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "high"}

    # 未带档位后缀的模型也不接受客户端覆盖，交给上游默认档位
    plain = build_generation_config({"reasoning_effort": "low"}, "gemini-4-neon")
    assert plain["thinkingConfig"] == {"includeThoughts": True}


def test_envelope_fields_and_session_id() -> None:
    messages = [{"role": "user", "content": "你好"}]
    envelope = build_envelope(messages, "gemini-3-pro", {}, "projects/1")
    assert envelope["model"] == "gemini-3-pro"
    assert envelope["project"] == "projects/1"
    assert envelope["userAgent"] == "antigravity"
    assert envelope["requestType"] == "agent"
    assert envelope["requestId"].startswith("agent-")
    session_id = envelope["request"]["sessionId"]
    assert session_id.startswith("-")
    assert build_envelope(messages, "gemini-3-pro", {}, None)["request"]["sessionId"] == session_id


def test_request_wraps_tools_and_system() -> None:
    request = to_gemini_request(
        [{"role": "user", "content": "hi"}],
        "gemini-3-pro",
        {"tools": [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}]},
    )
    assert request["tools"][0]["functionDeclarations"][0]["name"] == "ping"
    assert request["contents"][0]["parts"][0]["text"] == "hi"


def test_parse_response_extracts_thoughts_tools_and_usage() -> None:
    payload = {
        "response": {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "先想一下", "thought": True},
                            {"text": "我来查天气"},
                            {"functionCall": {"name": "weather", "args": {"city": "上海"}, "id": "toolu_1"}},
                        ],
                    },
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 10,
                "candidatesTokenCount": 7,
                "thoughtsTokenCount": 3,
                "totalTokenCount": 20,
            },
        }
    }
    result = parse_response(payload, "gemini-3-pro")
    message = result["choices"][0]["message"]
    assert message["content"] == "我来查天气"
    assert message["reasoning_content"] == "先想一下"
    assert message["tool_calls"][0]["id"] == "toolu_1"
    assert message["tool_calls"][0]["function"]["name"] == "weather"
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"city": "上海"}
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    assert result["usage"]["prompt_tokens"] == 10
    assert result["usage"]["completion_tokens"] == 10
    assert result["usage"]["total_tokens"] == 20
    assert result["usage"]["completion_tokens_details"]["reasoning_tokens"] == 3


def test_stream_translator_emits_openai_chunks() -> None:
    translator = StreamTranslator("gemini-3-pro")
    # 心跳帧没有 candidates，必须被忽略
    assert translator.feed({"response": None}) == []
    chunks = translator.feed({"response": {"candidates": [{"content": {"parts": [{"text": "你"}]}}]}})
    chunks += translator.feed({"response": {"candidates": [{"content": {"parts": [{"text": "好"}]}}]}})
    chunks += translator.feed(
        {
            "response": {
                "candidates": [{"content": {"parts": [{"text": "想", "thought": True}]}}],
                "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2, "totalTokenCount": 3},
            }
        }
    )
    # FINISH_REASON_UNSPECIFIED 不能当结束
    chunks += translator.feed(
        {"response": {"candidates": [{"content": {"parts": []}, "finishReason": "FINISH_REASON_UNSPECIFIED"}]}}
    )
    chunks += translator.finalize()
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert "".join(chunk["choices"][0]["delta"].get("content", "") for chunk in chunks) == "你好"
    assert "".join(chunk["choices"][0]["delta"].get("reasoning_content", "") for chunk in chunks) == "想"
    final = chunks[-1]
    assert final["choices"][0]["finish_reason"] == "stop"
    assert final["usage"]["total_tokens"] == 3


def test_stream_aggregator_merges_tool_calls() -> None:
    aggregator = StreamAggregator()
    aggregator.feed({"response": {"candidates": [{"content": {"parts": [{"text": "我查一下"}]}}]}})
    aggregator.feed(
        {
            "response": {
                "candidates": [
                    {
                        "content": {
                            "parts": [{"functionCall": {"name": "weather", "args": {"city": "北京"}, "id": "toolu_9"}}]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1, "totalTokenCount": 3},
            }
        }
    )
    payload = aggregator.payload("gemini-3-pro")
    message = payload["choices"][0]["message"]
    assert message["content"] == "我查一下"
    assert message["tool_calls"][0]["id"] == "toolu_9"
    assert payload["choices"][0]["finish_reason"] == "tool_calls"
    assert payload["usage"]["total_tokens"] == 3


def test_models_that_must_stream() -> None:
    assert requires_stream_for_non_stream("claude-sonnet-4-5") is True
    assert requires_stream_for_non_stream("gemini-3-pro-preview") is True
    assert requires_stream_for_non_stream("gemini-3-flash") is False


def test_oauth_start_returns_google_url(client: TestClient, auth_headers: dict[str, str]) -> None:
    account = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "Gemini", "provider": "antigravity"},
    ).json()
    with patch("app.services.gemini_oauth.oauth_client", return_value=(TEST_CLIENT_ID, TEST_CLIENT_SECRET)):
        response = client.get(f"/api/admin/accounts/{account['id']}/oauth/start", headers=auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["flow"] == "google"
    assert body["needs_paste"] is True
    url = body["authorize_url"]
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "access_type=offline" in url
    assert "prompt=select_account" in url
    assert "redirect_uri=http%3A%2F%2Flocalhost%3A8086" in url
    assert "code_challenge_method=S256" in url
    assert f"client_id={TEST_CLIENT_ID}" in url


def test_oauth_start_without_client_credentials_returns_400(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    account = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "Gemini2", "provider": "antigravity"},
    ).json()
    with patch("app.services.gemini_oauth.oauth_client", side_effect=ValueError("未配置客户端凭据")):
        response = client.get(f"/api/admin/accounts/{account['id']}/oauth/start", headers=auth_headers)
    assert response.status_code == 400


def test_google_callback_stores_token(client: TestClient, auth_headers: dict[str, str]) -> None:
    account = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "Gemini", "provider": "antigravity"},
    ).json()
    with patch("app.services.gemini_oauth.oauth_client", return_value=(TEST_CLIENT_ID, TEST_CLIENT_SECRET)):
        start = client.get(f"/api/admin/accounts/{account['id']}/oauth/start", headers=auth_headers)
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(start.json()["authorize_url"]).query)["state"][0]

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"access_token": "ya29.access", "refresh_token": "1//refresh", "expires_in": 3599}

    with patch("app.services.gemini_oauth.oauth_client", return_value=(TEST_CLIENT_ID, TEST_CLIENT_SECRET)), patch(
        "app.services.gemini_oauth.httpx.AsyncClient"
    ) as client_cls:
        instance = AsyncMock()
        instance.post = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(
            "/api/admin/oauth/callback",
            headers=auth_headers,
            json={
                "account_id": account["id"],
                "callback_url": f"http://localhost:8086/?state={state}&code=4/abc",
            },
        )
    assert response.status_code == 200, response.text
    detail = client.get(f"/api/admin/accounts/{account['id']}", headers=auth_headers)
    assert detail.json()["has_credential"] is True


def test_available_models_parsing_skips_disabled() -> None:
    from app.services.gemini_oauth import parse_available_models

    payload = {
        "models": {
            "gemini-3-pro-preview": {
                "displayName": "Gemini 3 Pro",
                "supportsImages": True,
                "maxTokens": 1048576,
                "maxOutputTokens": 65536,
            },
            "internal-chat-model": {"disabled": True},
            "chat_tab_1": {"maxTokens": 1000},
            "models/gemini-4-neon-medium": {"maxTokens": 2000},
        }
    }
    entries = parse_available_models(payload)
    assert [entry["id"] for entry in entries] == ["gemini-3-pro-preview", "gemini-4-neon-medium"]
    entry = entries[0]["entry"]
    assert entry["context_window"] == 1048576
    assert entry["max_output_tokens"] == 65536
    assert entry["modalities"]["input"] == ["text", "image"]


def test_quota_windows_parsing() -> None:
    from app.services.gemini_oauth import parse_quota_windows

    payload = {
        "quotaSummary": {
            "groups": [
                {
                    "displayName": "Gemini",
                    "buckets": [
                        {"window": "5h", "remainingFraction": 0.42, "resetTime": "2026-12-11T00:00:00Z"},
                        {"window": "weekly", "remainingFraction": 0.9, "resetTime": "2026-12-15T00:00:00Z"},
                    ],
                }
            ]
        }
    }
    windows = parse_quota_windows(payload)
    assert [window["window"] for window in windows] == ["5h", "weekly"]
    assert [window["label"] for window in windows] == ["5 小时额度", "周额度"]
    assert windows[0]["fraction"] == 0.42
    assert windows[0]["reset"] == "2026-12-11T00:00:00Z"


def test_quota_windows_label_groups_in_chinese() -> None:
    """上游 displayName 是英文通用描述时不能透出；同窗口多分组用产品线区分。"""
    from app.services.gemini_oauth import parse_quota_windows

    payload = {
        "groups": [
            {
                "buckets": [
                    {
                        "bucketId": "gemini-5h",
                        "displayName": "Five Hour Limit Remaining",
                        "window": "5h",
                        "remainingFraction": 0.2,
                        "resetTime": "2026-12-11T00:00:00Z",
                    },
                    {
                        "bucketId": "gemini-weekly",
                        "displayName": "Weekly Limit Remaining",
                        "window": "weekly",
                        "remainingFraction": 0.5,
                    },
                ]
            },
            {
                "buckets": [
                    {
                        "bucketId": "claude-5h",
                        "displayName": "Five Hour Limit Remaining",
                        "window": "5h",
                        "remainingFraction": 0.8,
                        "resetTime": "2026-12-11T01:00:00Z",
                    },
                    {
                        "bucketId": "claude-weekly",
                        "displayName": "Weekly Limit Remaining",
                        "window": "weekly",
                        "remainingFraction": 0.9,
                    },
                ]
            },
        ]
    }
    windows = parse_quota_windows(payload)
    assert [(window["window"], window["label"]) for window in windows] == [
        ("5h", "5 小时额度 · Claude"),
        ("5h", "5 小时额度 · Gemini"),
        ("weekly", "周额度 · Claude"),
        ("weekly", "周额度 · Gemini"),
    ]


def test_quota_windows_shorten_english_product_names() -> None:
    """上游分组名是 "Claude and GPT models" 这类长英文时，收敛成短产品名。"""
    from app.services.gemini_oauth import parse_quota_windows

    payload = {
        "groups": [
            {
                "displayName": "Gemini Models",
                "buckets": [{"window": "5h", "remainingFraction": 0.5}],
            },
            {
                "displayName": "Claude and GPT models",
                "buckets": [{"window": "5h", "remainingFraction": 0.8}],
            },
        ]
    }
    windows = parse_quota_windows(payload)
    assert [window["label"] for window in windows] == [
        "5 小时额度 · Claude / GPT",
        "5 小时额度 · Gemini",
    ]


def test_quota_windows_split_groups_without_bucket_ids() -> None:
    """没有 bucketId 时也要靠分组名拆开，不能被相同的英文 bucket 名合并。"""
    from app.services.gemini_oauth import parse_quota_windows

    payload = {
        "groups": [
            {
                "displayName": "Gemini",
                "buckets": [
                    {"window": "5h", "displayName": "Five Hour Limit Remaining", "remainingFraction": 0.5}
                ],
            },
            {
                "displayName": "Claude",
                "buckets": [
                    {"window": "5h", "displayName": "Five Hour Limit Remaining", "remainingFraction": 0.25}
                ],
            },
        ]
    }
    windows = parse_quota_windows(payload)
    assert [window["label"] for window in windows] == ["5 小时额度 · Claude", "5 小时额度 · Gemini"]
    assert [window["fraction"] for window in windows] == [0.25, 0.5]


def test_antigravity_quota_items_show_used_percent() -> None:
    """剩余 100% 应展示为已用 0%，重置时间按窗口挂到对应标签下。"""
    from app.providers.antigravity import AntigravityProvider

    provider = AntigravityProvider()
    account = SimpleNamespace(id=1, base_url="https://cloudcode-pa.googleapis.com")

    async def run():
        with (
            patch("app.providers.antigravity.access_token", AsyncMock(return_value="token")),
            patch.object(provider, "_project", AsyncMock(return_value="projects/p")),
            patch(
                "app.providers.antigravity.gemini_oauth.fetch_quota_summary",
                AsyncMock(
                    return_value={
                        "groups": [
                            {
                                "buckets": [
                                    {
                                        "bucketId": "gemini-5h",
                                        "window": "5h",
                                        "remainingFraction": 1,
                                        "resetTime": "2026-12-11T00:00:00Z",
                                    },
                                    {
                                        "bucketId": "gemini-weekly",
                                        "window": "weekly",
                                        "remainingFraction": 0.25,
                                        "resetTime": "2026-12-15T00:00:00Z",
                                    },
                                ]
                            }
                        ]
                    }
                ),
            ),
        ):
            return await provider.load_quota(account, "token")

    view = asyncio.run(run())
    assert view.ok is True
    progress = [item for item in view.items if item.type == "progress"]
    assert [(item.label, item.value) for item in progress] == [("5 小时额度", 0.0), ("周额度", 75.0)]
    notes = [item for item in view.items if item.type == "text"]
    assert [note.label for note in notes] == ["5 小时额度", "周额度"]
    assert notes[0].value == "重置时间：2026-12-11T00:00:00Z"


def test_provider_streams_through_translation() -> None:
    from app.providers.antigravity import AntigravityProvider

    class FakeResponse:
        status_code = 200

        async def aiter_lines(self):
            for line in [
                'data: {"response": {"candidates": [{"content": {"parts": [{"text": "你好"}]}}]}}',
                "",
                "data: {}",
                'data: {"response": {"candidates": [{"content": {"parts": []}, "finishReason": "STOP"}],'
                ' "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1, "totalTokenCount": 3}}}',
            ]:
                yield line

        async def aread(self):
            return b""

        async def aclose(self):
            return None

    class FakeClient:
        def build_request(self, *args, **kwargs):
            return object()

        async def send(self, request, stream=True):
            return FakeResponse()

        async def aclose(self):
            return None

    provider = AntigravityProvider()
    account = SimpleNamespace(id=1)

    async def run():
        with patch("app.providers.antigravity.httpx.AsyncClient", return_value=FakeClient()):
            stream = await provider._stream(["https://example.test"], {"model": "gemini-3-pro"}, "gemini-3-pro", "token")
            return [chunk async for chunk in stream]

    chunks = asyncio.run(run())
    text = "".join(chunk["choices"][0]["delta"].get("content", "") for chunk in chunks)
    assert text == "你好"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["total_tokens"] == 3


def test_429_does_not_retry_or_switch_endpoint() -> None:
    """429 直接交给调用方处理，不能自动换端点重试，避免把额度问题放大。"""
    import pytest

    from app.providers.antigravity import AntigravityError, AntigravityProvider

    calls: list[str] = []

    class FakeResponse:
        status_code = 429
        headers = {"x-request-id": "req-429"}

        async def aread(self):
            return json.dumps(
                {
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "Resource has been exhausted",
                    }
                }
            ).encode()

        async def aclose(self):
            return None

    class FakeClient:
        def build_request(self, method, url, **kwargs):
            calls.append(url)
            return object()

        async def send(self, request, stream=True):
            return FakeResponse()

        async def aclose(self):
            return None

    provider = AntigravityProvider()
    bases = ["https://daily.example", "https://prod.example"]

    async def run():
        with (
            patch("app.providers.antigravity.httpx.AsyncClient", return_value=FakeClient()),
            pytest.raises(AntigravityError) as caught,
        ):
            await provider._open_stream(bases, {"model": "gemini-4-neon-high"}, "token")
        return caught.value

    error = asyncio.run(run())
    assert error.status_code == 429
    assert calls == ["https://daily.example/v1internal:streamGenerateContent?alt=sse"]


def test_provider_opts_into_chat_bridge_for_responses() -> None:
    from app.providers import get_provider

    provider = get_provider("antigravity")
    assert provider.auth_type == "oauth"
    assert provider.responses_via_chat is True
    assert provider.supports_quota() is True


def test_gemini3_injects_antigravity_system_prompt() -> None:
    contents, system = openai_messages_to_gemini([{"role": "user", "content": "hi"}], "gemini-3-pro")
    assert system is not None
    parts = system["parts"]
    assert parts[0]["text"].startswith("You are Antigravity")
    assert "[ignore]" in parts[1]["text"]
    assert contents[0]["parts"][0]["text"] == "hi"


def test_blank_text_part_replaced_for_agent_models() -> None:
    contents, _ = openai_messages_to_gemini(
        [{"role": "user", "content": [{"type": "text", "text": "   "}, {"type": "text", "text": "ok"}]}],
        "gemini-3-pro",
    )
    assert contents[0]["parts"][0]["text"] == "."
    assert contents[0]["parts"][1]["text"] == "ok"


def test_false_429_system_fingerprints_are_sanitized() -> None:
    """OpenCode/OMP/Codex 的 systemInstruction 指纹会触发 Antigravity 假 429。"""
    system_text = (
        "Available tool: tools.opencode.session_move\n"
        "<system-conventions>\n"
        "RFC 2119: MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL.\n"
        "You are Codex, an agent based on GPT-5."
    )
    messages = [
        {"role": "system", "content": system_text},
        {"role": "user", "content": "hi"},
    ]

    _, system = openai_messages_to_gemini(messages, "gemini-4-neon-high")
    text = system["parts"][0]["text"]
    assert "tools.opencode.session_move" not in text
    assert 'tools["opencode"].session_move' in text
    assert "system-conventions" not in text
    assert "system_conventions" in text
    assert "an agent based on GPT-5" not in text

    # gemini-3 的 Antigravity 身份提示词保留，用户 system 同样清洗
    _, system3 = openai_messages_to_gemini(messages, "gemini-3-pro")
    joined = "\n".join(part["text"] for part in system3["parts"])
    assert joined.startswith("You are Antigravity")
    assert "tools.opencode.session_move" not in joined
    assert 'tools["opencode"].session_move' in joined


def test_unfinished_tool_turn_rejected() -> None:
    import pytest

    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_1", "function": {"name": "f", "arguments": "{}"}}],
        },
    ]
    with pytest.raises(ValueError):
        openai_messages_to_gemini(messages, "gemini-3-pro")


def test_assistant_tail_gets_continue_prompt() -> None:
    contents, _ = openai_messages_to_gemini(
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "半句话"}],
        "gemini-3-pro",
    )
    assert contents[-1]["role"] == "user"
    assert contents[-1]["parts"][0]["text"].startswith("Continue exactly")


def test_claude_tool_config_uses_validated_mode() -> None:
    request = to_gemini_request(
        [{"role": "user", "content": "hi"}],
        "claude-sonnet-4-5",
        {"tools": [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}]},
    )
    assert request["toolConfig"]["functionCallingConfig"]["mode"] == "VALIDATED"


def test_tool_arguments_string_is_passed_through() -> None:
    payload = {
        "response": {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"functionCall": {"name": "weather", "args": "{\"city\":\"北京\"}", "id": "toolu_2"}}
                        ]
                    },
                    "finishReason": "STOP",
                }
            ]
        }
    }
    result = parse_response(payload, "gemini-3-pro")
    arguments = result["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    assert arguments == '{"city":"北京"}'


def test_candidate_bases_defaults_to_daily_first(monkeypatch) -> None:
    """默认端点跟随官方客户端调用链：daily 优先，prod 兜底。"""
    from app.config import reset_settings
    from app.services import gemini_oauth

    monkeypatch.delenv("ANTIGRAVITY_BASE_URL", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_FALLBACK_BASE_URLS", raising=False)
    reset_settings()
    try:
        bases = gemini_oauth.candidate_bases(SimpleNamespace(base_url=""))
        assert bases == [
            "https://daily-cloudcode-pa.googleapis.com",
            "https://cloudcode-pa.googleapis.com",
        ]
        # 自定义主端点仍保留默认降级链
        custom = gemini_oauth.candidate_bases(SimpleNamespace(base_url="https://proxy.example.com"))
        assert custom == [
            "https://proxy.example.com",
            "https://cloudcode-pa.googleapis.com",
        ]
    finally:
        reset_settings()


def test_error_from_payload_keeps_structured_detail() -> None:
    """429 要从 google.rpc.Status 里带出端点、rpc 状态、额度和原始报文，供审计排查。"""
    from app.providers.antigravity import error_from_payload

    body = {
        "error": {
            "code": 429,
            "status": "RESOURCE_EXHAUSTED",
            "message": "Resource has been exhausted",
            "details": [
                {
                    "reason": "RATE_LIMIT_EXCEEDED",
                    "metadata": {"quotaResetTimeStamp": "2026-12-11T12:00:00Z"},
                }
            ],
        }
    }
    endpoint = "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse"
    error = error_from_payload(
        429,
        json.dumps(body),
        endpoint=endpoint,
        response_headers={"x-request-id": "req-1"},
    )
    assert error.status_code == 429
    assert error.detail["endpoint"] == endpoint
    assert error.detail["rpc_status"] == "RESOURCE_EXHAUSTED"
    assert error.detail["rpc_code"] == 429
    assert error.detail["quota_reset"] == "2026-12-11T12:00:00Z"
    assert error.detail["response_headers"] == {"x-request-id": "req-1"}
    assert "RESOURCE_EXHAUSTED" in error.detail["response_body"]
