from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient


def test_list_providers(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = client.get("/api/admin/providers", headers=auth_headers)
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()}
    assert ids == {
        "opencode_go",
        "grok",
        "deepseek",
        "zhipu",
        "openai_generic",
        "anthropic_generic",
        "antigravity",
    }
    by_id = {item["id"]: item for item in response.json()}
    assert by_id["openai_generic"]["label"] == "通用 OpenAI"
    assert by_id["openai_generic"]["base_url"] == "https://api.openai.com/v1"
    assert by_id["anthropic_generic"]["label"] == "通用 Anthropic"
    assert by_id["anthropic_generic"]["base_url"] == "https://api.anthropic.com/v1"
    assert by_id["zhipu"]["label"] == "智谱"
    assert by_id["zhipu"]["base_url"] == "https://open.bigmodel.cn/api/paas/v4"


def test_pin_account_sorts_before_others(client: TestClient, auth_headers: dict[str, str]) -> None:
    first = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "先创建", "provider": "deepseek", "api_key": "sk-first"},
    ).json()
    second = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "后创建", "provider": "deepseek", "api_key": "sk-second"},
    ).json()
    assert first["pinned"] is False

    pinned = client.patch(
        f"/api/admin/accounts/{second['id']}",
        headers=auth_headers,
        json={"pinned": True},
    )
    assert pinned.status_code == 200
    assert pinned.json()["pinned"] is True

    listed = client.get("/api/admin/accounts", headers=auth_headers)
    assert [item["id"] for item in listed.json()][:2] == [second["id"], first["id"]]


def test_create_account_encrypts_key(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-upstream-secret"},
    )
    assert created.status_code == 200
    body = created.json()
    assert body["provider"] == "deepseek"
    assert body["has_credential"] is True
    assert body.get("api_key") is None

    listed = client.get("/api/admin/accounts", headers=auth_headers)
    assert listed.json()[0]["api_key"] is None

    revealed = client.get(f"/api/admin/accounts/{body['id']}?reveal=1", headers=auth_headers)
    assert revealed.json()["api_key"] == "sk-upstream-secret"


def test_create_account_custom_base_url(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up", "base_url": " https://proxy.example/ds "},
    )
    assert created.status_code == 200
    assert created.json()["base_url"] == "https://proxy.example/ds"


def test_update_account_base_url(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]
    updated = client.patch(
        f"/api/admin/accounts/{account_id}",
        headers=auth_headers,
        json={"base_url": " https://proxy.example/v1 "},
    )
    assert updated.status_code == 200
    assert updated.json()["base_url"] == "https://proxy.example/v1"


def test_update_account_switches_provider(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    ).json()
    account_id = created["id"]
    assert created["base_url"] == "https://api.deepseek.com"
    client.post(
        f"/api/admin/accounts/{account_id}/models/custom",
        headers=auth_headers,
        json={"id": "deepseek-chat"},
    )

    switched = client.patch(
        f"/api/admin/accounts/{account_id}",
        headers=auth_headers,
        json={"provider": "zhipu"},
    )
    assert switched.status_code == 200
    body = switched.json()
    assert body["provider"] == "zhipu"
    assert body["auth_type"] == "api_key"
    assert body["base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert body["models"] == []
    assert body["last_probe_at"] is None


def test_update_account_switch_provider_keeps_custom_base_url(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    ).json()

    switched = client.patch(
        f"/api/admin/accounts/{created['id']}",
        headers=auth_headers,
        json={"provider": "zhipu", "base_url": "https://proxy.example/zhipu/v4"},
    )
    assert switched.status_code == 200
    assert switched.json()["provider"] == "zhipu"
    assert switched.json()["base_url"] == "https://proxy.example/zhipu/v4"


def test_update_account_rejects_unknown_provider(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    ).json()
    response = client.patch(
        f"/api/admin/accounts/{created['id']}",
        headers=auth_headers,
        json={"provider": "nope"},
    )
    assert response.status_code == 400
    assert "不支持的供应商" in response.json()["detail"]


def test_create_and_update_account_website_url(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={
            "name": "DS",
            "provider": "deepseek",
            "api_key": "sk-up",
            "website_url": " https://platform.deepseek.com/ ",
        },
    )
    assert created.status_code == 200
    account_id = created.json()["id"]
    assert created.json()["website_url"] == "https://platform.deepseek.com/"

    updated = client.patch(
        f"/api/admin/accounts/{account_id}",
        headers=auth_headers,
        json={"website_url": " https://console.example/ "},
    )
    assert updated.status_code == 200
    assert updated.json()["website_url"] == "https://console.example/"

    cleared = client.patch(
        f"/api/admin/accounts/{account_id}",
        headers=auth_headers,
        json={"website_url": ""},
    )
    assert cleared.status_code == 200
    assert cleared.json()["website_url"] is None


def test_account_website_url_requires_http_or_https(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "website_url": "javascript:alert(1)"},
    )
    assert response.status_code == 422


def test_delete_account(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]
    deleted = client.delete(f"/api/admin/accounts/{account_id}", headers=auth_headers)
    assert deleted.status_code == 200
    listed = client.get("/api/admin/accounts", headers=auth_headers)
    assert listed.json() == []


def test_delete_account_unbinds_and_disables_keys(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]
    client.post(
        "/api/admin/keys",
        headers=auth_headers,
        json={"name": "k", "account_id": account_id},
    )
    deleted = client.delete(f"/api/admin/accounts/{account_id}", headers=auth_headers)
    assert deleted.status_code == 200
    key = client.get("/api/admin/keys", headers=auth_headers).json()[0]
    assert key["account_id"] is None
    assert key["status"] == "disabled"


def test_delete_account_reassigns_multi_account_key(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    first = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "First", "provider": "deepseek", "api_key": "sk-first"},
    ).json()
    second = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "Second", "provider": "deepseek", "api_key": "sk-second"},
    ).json()
    created_key = client.post(
        "/api/admin/keys",
        headers=auth_headers,
        json={"name": "multi", "account_ids": [first["id"], second["id"]]},
    )
    assert created_key.status_code == 200
    key_id = created_key.json()["id"]

    deleted = client.delete(f"/api/admin/accounts/{first['id']}", headers=auth_headers)
    assert deleted.status_code == 200
    key = client.get(f"/api/admin/keys/{key_id}", headers=auth_headers).json()
    assert key["account_id"] == second["id"]
    assert [item["id"] for item in key["accounts"]] == [second["id"]]
    assert key["status"] == "active"


def test_delete_account_clears_skill_classification_refs(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "rightapi", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]
    updated = client.put(
        "/api/admin/skills/classification-settings",
        headers=auth_headers,
        json={
            "account_id": account_id,
            "model": "deepseek-chat",
            "enabled": True,
            "report_account_id": account_id,
            "report_model": "deepseek-chat",
            "report_enabled": True,
        },
    )
    assert updated.status_code == 200, updated.text
    usage = client.get(f"/api/admin/accounts/{account_id}/usage", headers=auth_headers)
    assert usage.status_code == 200, usage.text
    kinds = {item["kind"] for item in usage.json()["items"]}
    assert "skill_classification" in kinds
    assert "skill_report" in kinds
    assert usage.json()["has_relations"] is True

    deleted = client.delete(f"/api/admin/accounts/{account_id}", headers=auth_headers)
    assert deleted.status_code == 200, deleted.text
    settings = client.get("/api/admin/skills/classification-settings", headers=auth_headers).json()
    assert settings["account_id"] is None
    assert settings["enabled"] is False
    assert settings["report_account_id"] is None
    assert settings["report_enabled"] is False


def test_delete_account_usage_covers_keys_knowledge_and_voice(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]
    client.post(
        "/api/admin/keys",
        headers=auth_headers,
        json={"name": "only-this", "account_id": account_id},
    )
    knowledge = client.post(
        "/api/admin/mcp/knowledge/bases",
        headers=auth_headers,
        json={"name": "手册", "embedding_account_id": account_id, "embedding_model": "embedding-3"},
    )
    assert knowledge.status_code == 201, knowledge.text
    kb_id = knowledge.json()["id"]
    room = client.post(
        "/api/admin/voice/rooms",
        headers=auth_headers,
        json={"name": "书房", "polishMode": "error_fix", "polishAccountId": account_id, "polishModel": "deepseek-chat"},
    )
    assert room.status_code == 200, room.text

    usage = client.get(f"/api/admin/accounts/{account_id}/usage", headers=auth_headers).json()
    kinds = {item["kind"] for item in usage["items"]}
    assert {"api_key", "knowledge_base", "voice_room"} <= kinds
    assert any("无法恢复" in risk for risk in usage["risks"])

    deleted = client.delete(f"/api/admin/accounts/{account_id}", headers=auth_headers)
    assert deleted.status_code == 200, deleted.text
    leftover_kb = client.get("/api/admin/mcp/knowledge/bases", headers=auth_headers).json()
    match = next(item for item in leftover_kb if item["id"] == kb_id)
    assert match["embedding_account_id"] is None
    leftover_room = client.get(f"/api/admin/voice/rooms/{room.json()['roomId']}", headers=auth_headers).json()
    assert leftover_room["polishAccountId"] is None


def test_delete_account_usage_without_relations(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "lonely", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]
    usage = client.get(f"/api/admin/accounts/{account_id}/usage", headers=auth_headers).json()
    assert usage["has_relations"] is False
    assert usage["items"] == []
    assert any("无法恢复" in risk for risk in usage["risks"])
    deleted = client.delete(f"/api/admin/accounts/{account_id}", headers=auth_headers)
    assert deleted.status_code == 200


def test_delete_account_keeps_request_logs(client: TestClient, auth_headers: dict[str, str]) -> None:
    from unittest.mock import AsyncMock, patch

    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]
    key = client.post(
        "/api/admin/keys",
        headers=auth_headers,
        json={"name": "k", "account_id": account_id},
    ).json()
    key_id = key["id"]

    class FakeResponse:
        def model_dump(self) -> dict:
            return {
                "id": "chatcmpl-test",
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    with patch("app.services.proxy.call_chat", new=AsyncMock(return_value=FakeResponse())):
        proxied = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key['key']}"},
            json={"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert proxied.status_code == 200
    log = client.get("/api/admin/logs", headers=auth_headers).json()["items"][0]
    assert log["account_source"] == "upstream"
    assert client.delete(f"/api/admin/keys/{key_id}", headers=auth_headers).status_code == 200
    assert client.delete(f"/api/admin/accounts/{account_id}", headers=auth_headers).status_code == 200
    historical = client.get(f"/api/admin/logs/{log['id']}", headers=auth_headers)
    assert historical.status_code == 200
    assert historical.json()["account_source"] == "upstream"
    leftover = client.get("/api/admin/logs", headers=auth_headers).json()["items"][0]
    assert leftover["account_id"] == account_id
    assert leftover["account_name"] == "DS"
    assert leftover["api_key_id"] == key_id
    assert leftover["api_key_name"] == "k"


def test_probe_updates_account(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]

    class FakeResponse:
        status_code = 200
        text = '{"data":[]}'

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{account_id}/probe", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["ok"] is True
    detail = client.get(f"/api/admin/accounts/{account_id}", headers=auth_headers)
    assert detail.json()["last_probe_ok"] is True


def test_quota_deepseek(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "9.9"}]}

    with patch("app.providers.deepseek.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{account_id}/quota", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["items"][0] == {"label": "USD", "type": "text", "value": "$9.90"}
    assert body["items"][1]["label"] == "构成"
    assert "赠送 $0.00" in body["items"][1]["value"]
    assert "充值 $0.00" in body["items"][1]["value"]
    stored = client.get(f"/api/admin/accounts/{account_id}", headers=auth_headers)
    assert stored.json()["quota"]["items"][0]["value"] == "$9.90"


def test_quota_opencode_go_windows(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "OC", "provider": "opencode_go", "api_key": "sk-oc"},
    )
    account_id = created.json()["id"]

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {
                "usage": {
                    "rolling": {"status": "ok", "percent": 0, "resetsAt": "2026-08-14T19:33:32.193Z"},
                    "weekly": {"status": "ok", "percent": 4, "resetsAt": "2026-08-17T00:00:00.193Z"},
                    "monthly": {"status": "ok", "percent": 3, "resetsAt": "2026-09-01T13:50:58.193Z"},
                }
            }

    with patch("app.providers.opencode_go.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{account_id}/quota", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    items = body["items"]
    progress = {item["label"]: item["value"] for item in items if item["type"] == "progress"}
    texts = {item["label"]: item["value"] for item in items if item["type"] == "text"}
    assert progress["5 小时限额"] == 0
    assert progress["周限制"] == 4
    assert progress["月限制"] == 3
    assert "$0.00 / $12.00" in texts["5 小时限额"]
    assert "$1.20 / $30.00" in texts["周限制"]
    stored = client.get(f"/api/admin/accounts/{account_id}", headers=auth_headers)
    assert stored.json()["quota"]["items"][0]["label"] == "5 小时限额"


def test_zhipu_origin_strips_api_path() -> None:
    from app.providers.zhipu import zhipu_origin

    assert zhipu_origin("https://open.bigmodel.cn/api/paas/v4") == "https://open.bigmodel.cn"
    assert zhipu_origin("https://api.z.ai/api/coding/paas/v4") == "https://api.z.ai"
    assert zhipu_origin("") == "https://open.bigmodel.cn"


def test_parse_zhipu_limits() -> None:
    from app.providers.zhipu import zhipu_quota_items

    items = zhipu_quota_items(
        {
            "code": 200,
            "data": {
                "level": "pro",
                "limits": [
                    {
                        "type": "TOKENS_LIMIT",
                        "unit": 3,
                        "number": 5,
                        "percentage": 28,
                        "nextResetTime": 1780000000000,
                    },
                    {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 35},
                    {"type": "TIME_LIMIT", "unit": 5, "number": 1, "percentage": 15},
                ],
            },
        }
    )
    progress = {item.label: item.value for item in items if item.type == "progress"}
    texts = {item.label: item.value for item in items if item.type == "text"}
    assert progress["5 小时限额"] == 28
    assert progress["周限制"] == 35
    assert progress["工具额度"] == 15
    assert "重置时间：" in texts["5 小时限额"]
    assert texts["套餐"] == "pro"


def test_parse_zhipu_pay_as_you_go_quota() -> None:
    """按量计费 / 资源包账号：limits 只给剩余与总数，展示为剩余/总并推算进度。"""
    from app.providers.zhipu import zhipu_quota_items

    items = zhipu_quota_items(
        {
            "code": 200,
            "data": {
                "limits": [
                    {"type": "CREDIT_LIMIT", "remaining": 3000, "number": 10000},
                ]
            },
        }
    )
    progress = {item.label: item.value for item in items if item.type == "progress"}
    texts = {item.label: item.value for item in items if item.type == "text"}
    assert progress["积分额度"] == 70.0
    assert texts["积分额度"] == "剩余 3000 / 10000"


def test_quota_zhipu_windows(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "ZP", "provider": "zhipu", "api_key": "sk-zp"},
    ).json()

    class FakeResponse:
        status_code = 200
        text = "{}"

        def json(self) -> dict:
            return {
                "success": True,
                "data": {
                    "level": "lite",
                    "limits": [
                        {
                            "type": "TOKENS_LIMIT",
                            "unit": 3,
                            "number": 5,
                            "percentage": 42,
                            "nextResetTime": 1780000000000,
                        },
                        {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 8},
                    ],
                },
            }

    with patch("app.providers.zhipu.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{created['id']}/quota", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    progress = {item["label"]: item["value"] for item in body["items"] if item["type"] == "progress"}
    assert progress["5 小时限额"] == 42
    assert progress["周限制"] == 8
    assert instance.get.await_args.args[0] == "https://open.bigmodel.cn/api/monitor/usage/quota/limit"
    assert instance.get.await_args.kwargs["headers"]["Authorization"] == "Bearer sk-zp"
    stored = client.get(f"/api/admin/accounts/{created['id']}", headers=auth_headers)
    assert stored.json()["quota"]["items"][0]["label"] == "5 小时限额"


def test_quota_zhipu_pay_as_you_go(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "ZP-payg", "provider": "zhipu", "api_key": "sk-zp"},
    ).json()

    class FakeResponse:
        status_code = 200
        text = "{}"

        def json(self) -> dict:
            return {
                "code": 200,
                "msg": "success",
                "data": {
                    "limits": [
                        {"type": "CREDIT_LIMIT", "remaining": 4200, "number": 6000},
                    ]
                },
            }

    with patch("app.providers.zhipu.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{created['id']}/quota", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    progress = {item["label"]: item["value"] for item in body["items"] if item["type"] == "progress"}
    texts = {item["label"]: item["value"] for item in body["items"] if item["type"] == "text"}
    assert progress["积分额度"] == 30.0
    assert texts["积分额度"] == "剩余 4200 / 6000"


def test_quota_zhipu_reports_plan_error(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "ZP-plan", "provider": "zhipu", "api_key": "sk-zp"},
    ).json()

    class FakeResponse:
        status_code = 200
        text = "{}"

        def json(self) -> dict:
            return {"success": False, "msg": "当前用户不存在coding plan"}

    with patch("app.providers.zhipu.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{created['id']}/quota", headers=auth_headers)

    body = response.json()
    assert body["ok"] is False
    assert "coding plan" in body["message"]


def test_quota_zhipu_reports_invalid_key(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "ZP-bad", "provider": "zhipu", "api_key": "sk-zp"},
    ).json()

    class FakeResponse:
        status_code = 401
        text = "unauthorized"

        def json(self) -> dict:
            return {}

    with patch("app.providers.zhipu.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{created['id']}/quota", headers=auth_headers)

    body = response.json()
    assert body["ok"] is False
    assert "凭证无效" in body["message"]


def test_parse_grok_weekly_window() -> None:
    from app.providers.grok import grok_quota_items

    items = grok_quota_items(
        {
            "config": {
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "start": "2026-08-09T09:32:10.577883+00:00",
                    "end": "2026-08-16T09:32:10.577883+00:00",
                },
                "creditUsagePercent": 25.0,
                "productUsage": [{"product": "GrokBuild", "usagePercent": 25.0}],
            }
        }
    )
    assert items[0].label == "周限制"
    assert items[0].type == "progress"
    assert items[0].value == 25.0
    assert items[1].type == "text"
    assert items[1].value == "重置时间：2026-08-16T09:32:10.577883+00:00"


def test_quota_grok_weekly(client: TestClient, auth_headers: dict[str, str]) -> None:
    from urllib.parse import parse_qs, urlparse

    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "Grok", "provider": "grok"},
    ).json()
    start = client.get(f"/api/admin/accounts/{created['id']}/oauth/start", headers=auth_headers)
    state = parse_qs(urlparse(start.json()["authorize_url"]).query)["state"][0]

    class TokenResponse:
        status_code = 200

        def json(self) -> dict:
            return {"access_token": "access-xyz", "refresh_token": "refresh-xyz", "expires_in": 3600}

    class UserResponse:
        status_code = 200
        text = "{}"

        def json(self) -> dict:
            return {"userId": "user-123"}

    class BillingResponse:
        status_code = 200
        text = "{}"

        def json(self) -> dict:
            return {
                "config": {
                    "currentPeriod": {
                        "type": "USAGE_PERIOD_TYPE_WEEKLY",
                        "end": "2026-08-16T09:32:10.577883+00:00",
                    },
                    "creditUsagePercent": 25.0,
                }
            }

    with patch("app.services.grok_oauth.httpx.AsyncClient") as token_client:
        token_instance = AsyncMock()
        token_instance.post = AsyncMock(return_value=TokenResponse())
        token_instance.__aenter__.return_value = token_instance
        token_instance.__aexit__.return_value = None
        token_client.return_value = token_instance
        callback = client.get(
            "/api/admin/oauth/grok/callback",
            params={"code": "abc", "state": state},
            follow_redirects=False,
        )
    assert callback.status_code in {302, 307}

    with patch("app.providers.grok.httpx.AsyncClient") as billing_client:
        billing_instance = AsyncMock()
        billing_instance.get = AsyncMock(
            side_effect=lambda url, **kwargs: UserResponse()
            if url.endswith("/v1/user")
            else BillingResponse()
        )
        billing_instance.__aenter__.return_value = billing_instance
        billing_instance.__aexit__.return_value = None
        billing_client.return_value = billing_instance
        response = client.post(f"/api/admin/accounts/{created['id']}/quota", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["items"][0] == {"label": "周限制", "type": "progress", "value": 25.0}
    assert body["items"][1]["value"] == "重置时间：2026-08-16T09:32:10.577883+00:00"
    calls = billing_instance.get.await_args_list
    assert calls[0].args[0].endswith("/v1/user")
    billing_call = calls[-1]
    assert billing_call.args[0].endswith("/billing?format=credits")
    assert billing_call.kwargs["headers"]["x-userid"] == "user-123"


def test_parse_grok_user_id() -> None:
    from app.providers.grok import parse_grok_user_id

    assert parse_grok_user_id({"userId": "user-1"}) == "user-1"
    assert parse_grok_user_id({"userId": "  user-2  "}) == "user-2"
    assert parse_grok_user_id({"userId": ""}) is None
    assert parse_grok_user_id({}) is None
    assert parse_grok_user_id(None) is None


def test_quota_http_timeout_bounds_connect() -> None:
    from app.config import get_settings
    from app.providers.base import quota_http_timeout

    timeout = quota_http_timeout()
    assert timeout.connect == 5.0
    assert timeout.read == get_settings().quota_timeout_seconds


def test_quota_opencode_go_connect_timeout_returns_reason(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    import httpx

    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "OC-timeout", "provider": "opencode_go", "api_key": "sk-oc"},
    ).json()

    with patch("app.providers.opencode_go.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(side_effect=httpx.ConnectTimeout(""))
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{created['id']}/quota", headers=auth_headers)

    body = response.json()
    assert body["ok"] is False
    assert "额度查询失败" in body["message"]


def test_quota_generic_providers_skip_network(client: TestClient, auth_headers: dict[str, str]) -> None:
    for provider_id in ("openai_generic", "anthropic_generic"):
        created = client.post(
            "/api/admin/accounts",
            headers=auth_headers,
            json={"name": provider_id, "provider": provider_id, "api_key": "sk-up"},
        )
        assert created.status_code == 200
        assert created.json()["base_url"] in {"https://api.openai.com/v1", "https://api.anthropic.com/v1"}
        assert created.json()["quota"] is None

        with patch("app.providers.base.httpx.AsyncClient") as client_cls:
            response = client.post(f"/api/admin/accounts/{created.json()['id']}/quota", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["ok"] is False
        assert response.json()["message"] == "通用供应商不支持查询余额"
        client_cls.assert_not_called()


def test_anthropic_generic_probe_uses_x_api_key(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "Claude", "provider": "anthropic_generic", "api_key": "sk-ant"},
    )
    account_id = created.json()["id"]

    class FakeResponse:
        status_code = 200
        text = '{"data":[]}'

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{account_id}/probe", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["ok"] is True
    headers = instance.get.await_args.kwargs["headers"]
    assert headers["x-api-key"] == "sk-ant"
    assert headers["anthropic-version"] == "2023-06-01"
    assert "Authorization" not in headers
    assert instance.get.await_args.args[0] == "https://api.anthropic.com/v1/models"


def test_list_account_models(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]}

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        response = client.post(f"/api/admin/accounts/{account_id}/models", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert [item["id"] for item in response.json()["models"]] == ["deepseek-chat", "deepseek-reasoner"]
    stored = client.get(f"/api/admin/accounts/{account_id}", headers=auth_headers)
    assert [item["id"] for item in stored.json()["models"]] == ["deepseek-chat", "deepseek-reasoner"]
    chat = stored.json()["models"][0]
    assert chat["context_window"] == 128000
    assert chat["max_output_tokens"] == 16000
    assert chat["enabled"] is True
    assert stored.json()["models"][1]["reasoning"] is True


def test_model_override_survives_refresh(client: TestClient, auth_headers: dict[str, str]) -> None:
    from unittest.mock import AsyncMock, patch

    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]}

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        client.post(f"/api/admin/accounts/{account_id}/models", headers=auth_headers)

    updated = client.patch(
        f"/api/admin/accounts/{account_id}/models/deepseek-chat",
        headers=auth_headers,
        json={"context_window": 32000, "reasoning": True, "modalities": {"input": ["text", "image"], "output": ["text"]}},
    )
    assert updated.status_code == 200
    assert updated.json()["context_window"] == 32000
    assert updated.json()["reasoning"] is True
    assert updated.json()["overridden"] == ["context_window", "modalities", "reasoning"]

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        client.post(f"/api/admin/accounts/{account_id}/models", headers=auth_headers)

    stored = client.get(f"/api/admin/accounts/{account_id}", headers=auth_headers).json()
    chat = next(item for item in stored["models"] if item["id"] == "deepseek-chat")
    assert chat["context_window"] == 32000
    assert chat["reasoning"] is True
    assert "image" in chat["modalities"]["input"]

    cleared = client.patch(
        f"/api/admin/accounts/{account_id}/models/deepseek-chat",
        headers=auth_headers,
        json={"clear": True},
    )
    assert cleared.status_code == 200
    assert cleared.json()["overridden"] == []
    assert cleared.json()["context_window"] == 128000


def test_disable_model_survives_refresh(client: TestClient, auth_headers: dict[str, str]) -> None:
    from unittest.mock import AsyncMock, patch

    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]}

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        client.post(f"/api/admin/accounts/{account_id}/models", headers=auth_headers)

    disabled = client.patch(
        f"/api/admin/accounts/{account_id}/models/deepseek-chat",
        headers=auth_headers,
        json={"enabled": False},
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        client.post(f"/api/admin/accounts/{account_id}/models", headers=auth_headers)

    stored = client.get(f"/api/admin/accounts/{account_id}", headers=auth_headers).json()
    chat = next(item for item in stored["models"] if item["id"] == "deepseek-chat")
    reasoner = next(item for item in stored["models"] if item["id"] == "deepseek-reasoner")
    assert chat["enabled"] is False
    assert reasoner["enabled"] is True


def test_model_override_rejects_invalid_payload(client: TestClient, auth_headers: dict[str, str]) -> None:
    from unittest.mock import AsyncMock, patch

    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"data": [{"id": "deepseek-chat"}]}

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        client.post(f"/api/admin/accounts/{account_id}/models", headers=auth_headers)

    negative = client.patch(
        f"/api/admin/accounts/{account_id}/models/deepseek-chat",
        headers=auth_headers,
        json={"context_window": -1},
    )
    assert negative.status_code == 422
    bad_modalities = client.patch(
        f"/api/admin/accounts/{account_id}/models/deepseek-chat",
        headers=auth_headers,
        json={"modalities": {"foo": ["text"]}},
    )
    assert bad_modalities.status_code == 422


def test_refreshing_agent_account_models_updates_agent_route(client: TestClient, auth_headers: dict[str, str], monkeypatch) -> None:
    from app.routers.local_agent import _sync_agent

    _sync_agent("macbook-studio", {"deepseek-local": {"id": "deepseek-local", "name": "DeepSeek", "provider": "deepseek"}})
    account = client.get("/api/admin/accounts?include_agent=true", headers=auth_headers).json()[0]

    async def fake_list_account_models(stored_account) -> dict[str, object]:
        stored_account.models_json = '["deepseek-chat", "deepseek-reasoner"]'
        from app.clock import utcnow

        stored_account.models_updated_at = utcnow()
        return {"ok": True, "models": ["deepseek-chat", "deepseek-reasoner"], "source": "upstream"}

    monkeypatch.setattr("app.routers.admin_accounts.list_account_models", fake_list_account_models)
    response = client.post(f"/api/admin/accounts/{account['id']}/models", headers=auth_headers)

    assert response.status_code == 200
    detail = client.get("/api/admin/agents/macbook-studio", headers=auth_headers)
    assert [item["id"] for item in detail.json()["routes"][0]["models"]] == ["deepseek-chat", "deepseek-reasoner"]


def test_export_import_accounts_roundtrip(client: TestClient, auth_headers: dict[str, str]) -> None:
    client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-upstream-secret"},
    )
    client.post("/api/admin/accounts", headers=auth_headers, json={"name": "Grok", "provider": "grok"})
    exported = client.post(
        "/api/admin/accounts/export",
        headers=auth_headers,
        json={"password": "long-pass-1"},
    )
    assert exported.status_code == 200
    envelope = exported.json()
    assert envelope["kdf"] == "pbkdf2_sha256"
    assert "ciphertext" in envelope

    imported = client.post(
        "/api/admin/accounts/import",
        headers=auth_headers,
        json={"password": "long-pass-1", "payload": envelope},
    )
    assert imported.status_code == 200
    assert imported.json()["created"] == 2
    names = {item["name"] for item in client.get("/api/admin/accounts", headers=auth_headers).json()}
    assert "DS" in names
    assert "DS（1）" in names
    assert "Grok" in names
    assert "Grok（1）" in names

    copy = next(item for item in client.get("/api/admin/accounts", headers=auth_headers).json() if item["name"] == "DS（1）")
    revealed = client.get(f"/api/admin/accounts/{copy['id']}?reveal=1", headers=auth_headers).json()
    assert revealed["api_key"] == "sk-upstream-secret"
    grok_copy = next(item for item in client.get("/api/admin/accounts", headers=auth_headers).json() if item["name"] == "Grok（1）")
    assert grok_copy["has_credential"] is False


def test_export_import_skips_grok_oauth_tokens(client: TestClient, auth_headers: dict[str, str]) -> None:
    import json

    from sqlalchemy import select

    from app.crypto import decrypt_with_password
    from app.db import get_session_factory
    from app.models import OAuthToken

    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "Grok", "provider": "grok"},
    ).json()
    client.get(f"/api/admin/accounts/{created['id']}/oauth/start", headers=auth_headers)

    class TokenResponse:
        status_code = 200

        def json(self) -> dict:
            return {"access_token": "access-xyz", "refresh_token": "refresh-xyz", "expires_in": 3600}

    with patch("app.services.grok_oauth.httpx.AsyncClient") as token_client:
        instance = AsyncMock()
        instance.post = AsyncMock(return_value=TokenResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        token_client.return_value = instance
        completed = client.post(
            "/api/admin/oauth/grok/callback",
            headers=auth_headers,
            json={"account_id": created["id"], "callback_url": "bare-auth-code"},
        )
    assert completed.status_code == 200, completed.text
    assert client.get(f"/api/admin/accounts/{created['id']}", headers=auth_headers).json()["has_credential"] is True

    envelope = client.post(
        "/api/admin/accounts/export",
        headers=auth_headers,
        json={"password": "long-pass-1"},
    ).json()
    payload = json.loads(decrypt_with_password(envelope, "long-pass-1"))
    grok_entry = next(item for item in payload["accounts"] if item["name"] == "Grok")
    assert grok_entry["api_key"] is None
    assert "oauth_token" not in grok_entry
    assert "access_token" not in grok_entry
    assert "refresh_token" not in grok_entry

    imported = client.post(
        "/api/admin/accounts/import",
        headers=auth_headers,
        json={"password": "long-pass-1", "payload": envelope},
    )
    assert imported.status_code == 200
    copy = next(item for item in client.get("/api/admin/accounts", headers=auth_headers).json() if item["name"] == "Grok（1）")
    assert copy["has_credential"] is False

    session = get_session_factory()()
    try:
        token_account_ids = set(session.scalars(select(OAuthToken.account_id)).all())
        assert created["id"] in token_account_ids
        assert copy["id"] not in token_account_ids
    finally:
        session.close()


def test_export_password_too_short(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = client.post("/api/admin/accounts/export", headers=auth_headers, json={"password": "short"})
    assert response.status_code == 400


def test_add_custom_model(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "ZP", "provider": "openai_generic", "api_key": "sk-up", "base_url": "https://example.com/v1"},
    )
    account_id = created.json()["id"]

    added = client.post(
        f"/api/admin/accounts/{account_id}/models/custom",
        headers=auth_headers,
        json={"id": "embedding-3"},
    )
    assert added.status_code == 200, added.text
    assert added.json()["created"] is True
    assert added.json()["model"]["id"] == "embedding-3"
    assert added.json()["model"]["source"] == "custom"
    assert added.json()["model"]["enabled"] is True

    stored = client.get(f"/api/admin/accounts/{account_id}", headers=auth_headers).json()
    custom = next(item for item in stored["models"] if item["id"] == "embedding-3")
    assert custom["source"] == "custom"

    again = client.post(
        f"/api/admin/accounts/{account_id}/models/custom",
        headers=auth_headers,
        json={"id": "embedding-3"},
    )
    assert again.status_code == 200
    assert again.json()["created"] is False

    blank = client.post(
        f"/api/admin/accounts/{account_id}/models/custom",
        headers=auth_headers,
        json={"id": "   "},
    )
    assert blank.status_code == 422 or blank.status_code == 400


def test_custom_model_survives_refresh(client: TestClient, auth_headers: dict[str, str]) -> None:
    from unittest.mock import AsyncMock, patch

    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "ZP", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]
    client.post(
        f"/api/admin/accounts/{account_id}/models/custom",
        headers=auth_headers,
        json={"id": "embedding-3"},
    )

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"data": [{"id": "deepseek-chat"}]}

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        refreshed = client.post(f"/api/admin/accounts/{account_id}/models", headers=auth_headers)

    ids = [item["id"] for item in refreshed.json()["models"]]
    assert "deepseek-chat" in ids
    assert "embedding-3" in ids
    stored = client.get(f"/api/admin/accounts/{account_id}", headers=auth_headers).json()
    custom = next(item for item in stored["models"] if item["id"] == "embedding-3")
    assert custom["source"] == "custom"


def test_remove_custom_model(client: TestClient, auth_headers: dict[str, str]) -> None:
    from unittest.mock import AsyncMock, patch

    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    account_id = created.json()["id"]
    client.post(
        f"/api/admin/accounts/{account_id}/models/custom",
        headers=auth_headers,
        json={"id": "embedding-3"},
    )

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"data": [{"id": "deepseek-chat"}]}

    with patch("app.providers.base.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(return_value=FakeResponse())
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        client.post(f"/api/admin/accounts/{account_id}/models", headers=auth_headers)

    upstream = client.delete(
        f"/api/admin/accounts/{account_id}/models/custom/deepseek-chat",
        headers=auth_headers,
    )
    assert upstream.status_code == 400

    removed = client.delete(
        f"/api/admin/accounts/{account_id}/models/custom/embedding-3",
        headers=auth_headers,
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["removed"] is True

    stored = client.get(f"/api/admin/accounts/{account_id}", headers=auth_headers).json()
    assert "embedding-3" not in [item["id"] for item in stored["models"]]

    missing = client.delete(
        f"/api/admin/accounts/{account_id}/models/custom/embedding-3",
        headers=auth_headers,
    )
    assert missing.status_code == 404


def test_import_wrong_password(client: TestClient, auth_headers: dict[str, str]) -> None:
    client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    )
    envelope = client.post(
        "/api/admin/accounts/export",
        headers=auth_headers,
        json={"password": "long-pass-1"},
    ).json()
    failed = client.post(
        "/api/admin/accounts/import",
        headers=auth_headers,
        json={"password": "long-pass-2", "payload": envelope},
    )
    assert failed.status_code == 400


def _create_pinned(client: TestClient, auth_headers: dict[str, str], name: str) -> dict:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": name, "provider": "deepseek", "api_key": f"sk-{name}"},
    ).json()
    pinned = client.patch(
        f"/api/admin/accounts/{created['id']}",
        headers=auth_headers,
        json={"pinned": True},
    )
    assert pinned.status_code == 200
    return pinned.json()


def test_reorder_pinned_accounts(client: TestClient, auth_headers: dict[str, str]) -> None:
    first = _create_pinned(client, auth_headers, "a")
    second = _create_pinned(client, auth_headers, "b")
    third = _create_pinned(client, auth_headers, "c")
    # 新置顶追加到末尾
    assert [first["pin_order"], second["pin_order"], third["pin_order"]] == [1, 2, 3]

    response = client.put(
        "/api/admin/accounts/pinned-order",
        headers=auth_headers,
        json={"account_ids": [third["id"], first["id"], second["id"]]},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}

    listed = client.get("/api/admin/accounts", headers=auth_headers).json()
    ids = [item["id"] for item in listed]
    assert ids[:3] == [third["id"], first["id"], second["id"]]
    assert [item["pin_order"] for item in listed[:3]] == [1, 2, 3]

    dashboard = client.get("/api/admin/dashboard", headers=auth_headers).json()
    assert [item["id"] for item in dashboard["quotas"]][:3] == [third["id"], first["id"], second["id"]]


def test_reorder_pinned_accounts_rejects_unpinned(client: TestClient, auth_headers: dict[str, str]) -> None:
    pinned = _create_pinned(client, auth_headers, "pinned")
    plain = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "plain", "provider": "deepseek", "api_key": "sk-plain"},
    ).json()

    response = client.put(
        "/api/admin/accounts/pinned-order",
        headers=auth_headers,
        json={"account_ids": [pinned["id"], plain["id"]]},
    )
    assert response.status_code == 400
    assert "置顶" in response.text

    missing = client.put(
        "/api/admin/accounts/pinned-order",
        headers=auth_headers,
        json={"account_ids": [99999]},
    )
    assert missing.status_code == 404
