import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from app.clock import utcnow
from app.db import get_session_factory
from app.models import UpstreamAccount
from app.providers.quota_adapters import (
    format_new_api_quota,
    new_api_origin,
    new_api_quota_items,
    parse_new_api_status,
    right_code_quota_items,
)
from app.services.quota import accounts_due_for_quota_refresh, quota_account_stats, refresh_due_quotas


def test_new_api_origin_resolution() -> None:
    assert new_api_origin("https://4router.net/v1") == "https://4router.net"
    assert new_api_origin("https://hk.4router.net/v1/chat/completions") == "https://hk.4router.net"
    assert new_api_origin("https://api.relay.example/v1", "https://panel.relay.example/") == "https://panel.relay.example"
    assert (
        new_api_origin("https://api.relay.example/v1", "https://panel.relay.example/newapi/v1")
        == "https://panel.relay.example/newapi"
    )


def test_parse_new_api_status_and_formatting() -> None:
    # 4Router 实测 /api/status 配置：CNY + quota_per_unit=500000 + usd_exchange_rate=1
    cfg_cny = parse_new_api_status(
        {
            "success": True,
            "data": {
                "quota_per_unit": 500000,
                "display_in_currency": True,
                "quota_display_type": "CNY",
                "usd_exchange_rate": 1,
            },
        }
    )
    assert format_new_api_quota(1_250_000, cfg_cny) == ("CNY", "¥2.50")

    cfg_usd = parse_new_api_status(
        {
            "success": True,
            "data": {
                "quota_per_unit": 500000,
                "display_in_currency": True,
                "quota_display_type": "USD",
            },
        }
    )
    assert format_new_api_quota(5_000_000, cfg_usd) == ("USD", "$10.00")

    cfg_tokens = parse_new_api_status(
        {
            "success": True,
            "data": {
                "display_in_currency": False,
                "quota_display_type": "TOKENS",
            },
        }
    )
    assert format_new_api_quota(123456, cfg_tokens) == ("剩余额度", "123,456 tokens")

    cfg_custom = parse_new_api_status(
        {
            "success": True,
            "data": {
                "quota_per_unit": 500000,
                "display_in_currency": True,
                "quota_display_type": "CUSTOM",
                "custom_currency_symbol": "¤",
                "custom_currency_exchange_rate": 7.2,
            },
        }
    )
    assert format_new_api_quota(500_000, cfg_custom) == ("余额", "¤7.20")


def test_new_api_quota_items_builds_balance_and_notes() -> None:
    cfg = parse_new_api_status(
        {
            "data": {
                "quota_per_unit": 500000,
                "display_in_currency": True,
                "quota_display_type": "CNY",
                "usd_exchange_rate": 1,
            }
        }
    )
    items = new_api_quota_items(
        {
            "quota": 2_500_000,
            "used_quota": 750_000,
            "request_count": 42,
            "group": "claudeMax",
            "status": 1,
        },
        cfg,
    )
    assert [(i.label, i.type, i.value) for i in items] == [
        ("CNY", "text", "¥5.00"),
        ("已用额度", "text", "¥1.50"),
        ("请求次数", "text", "42"),
        ("分组", "text", "claudeMax"),
    ]


def test_generic_provider_exposes_custom_quota_capability(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    response = client.get("/api/admin/providers", headers=auth_headers)
    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    assert by_id["openai_generic"]["supports_quota"] is False
    assert by_id["openai_generic"]["supports_custom_quota"] is True
    assert by_id["anthropic_generic"]["supports_custom_quota"] is True
    assert by_id["deepseek"]["supports_custom_quota"] is False


def test_openai_generic_new_api_quota_crud_and_fetch(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={
            "name": "4Router",
            "provider": "openai_generic",
            "base_url": "https://4router.net/v1",
            "api_key": "sk-chat-key",
            "quota_mode": "new_api",
            "quota_token": "Bearer sys-access-token-secret",
            "quota_user_id": "10086",
        },
    )
    assert created.status_code == 200
    body = created.json()
    account_id = body["id"]
    assert body["supports_quota"] is True
    assert body["quota_mode"] == "new_api"
    assert body["has_quota_token"] is True
    assert body["quota_token"] is None
    assert body["quota_user_id"] == "10086"

    revealed = client.get(f"/api/admin/accounts/{account_id}?reveal=1", headers=auth_headers)
    assert revealed.status_code == 200
    assert revealed.json()["quota_token"] == "Bearer sys-access-token-secret"

    calls: list[tuple[str, dict[str, str]]] = []

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self) -> dict:
            return self._payload

    async def fake_get(url: str, headers: dict[str, str] | None = None):
        calls.append((url, dict(headers or {})))
        if url.endswith("/api/status"):
            return FakeResponse(
                200,
                {
                    "success": True,
                    "data": {
                        "quota_per_unit": 500000,
                        "display_in_currency": True,
                        "quota_display_type": "CNY",
                        "usd_exchange_rate": 1,
                    },
                },
            )
        assert url == "https://4router.net/api/user/self"
        return FakeResponse(
            200,
            {
                "success": True,
                "message": "",
                "data": {
                    "id": 10086,
                    "quota": 10_000_000,
                    "used_quota": 2_500_000,
                    "request_count": 128,
                    "group": "default",
                    "status": 1,
                },
            },
        )

    with patch("app.providers.quota_adapters.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(side_effect=fake_get)
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        quota_resp = client.post(f"/api/admin/accounts/{account_id}/quota", headers=auth_headers)

    assert quota_resp.status_code == 200
    quota_body = quota_resp.json()
    assert quota_body["ok"] is True
    assert quota_body["items"][0] == {"label": "CNY", "type": "text", "value": "¥20.00"}
    assert quota_body["items"][1] == {"label": "已用额度", "type": "text", "value": "¥5.00"}

    # 校验请求头：自动剥离重复的 Bearer 前缀并带上 New-Api-User
    self_call = next(headers for url, headers in calls if url.endswith("/api/user/self"))
    assert self_call["Authorization"] == "Bearer sys-access-token-secret"
    assert self_call["New-Api-User"] == "10086"

    # 置顶后概览面板应展示该账号额度
    client.patch(f"/api/admin/accounts/{account_id}", headers=auth_headers, json={"pinned": True})
    dashboard = client.get("/api/admin/dashboard", headers=auth_headers)
    assert dashboard.status_code == 200
    quota_cards = dashboard.json()["quotas"]
    card = next((item for item in quota_cards if item["id"] == account_id), None)
    assert card is not None
    assert card["ok"] is True
    assert card["items"][0]["value"] == "¥20.00"

    # 清空令牌后应提示缺少系统访问令牌
    cleared = client.patch(
        f"/api/admin/accounts/{account_id}",
        headers=auth_headers,
        json={"clear_quota_token": True},
    )
    assert cleared.status_code == 200
    assert cleared.json()["has_quota_token"] is False

    missing_resp = client.post(f"/api/admin/accounts/{account_id}/quota", headers=auth_headers)
    assert missing_resp.status_code == 200
    assert missing_resp.json()["ok"] is False
    assert "系统访问令牌" in missing_resp.json()["message"]

    # 关闭额度查询后 supports_quota 变为 False
    turned_off = client.patch(
        f"/api/admin/accounts/{account_id}",
        headers=auth_headers,
        json={"quota_mode": "none"},
    )
    assert turned_off.status_code == 200
    assert turned_off.json()["supports_quota"] is False
    assert turned_off.json()["quota"] is None


def test_new_api_quota_handles_http200_success_false_and_network_error(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={
            "name": "4Router Err",
            "provider": "openai_generic",
            "base_url": "https://4router.net/v1",
            "quota_mode": "new_api",
            "quota_token": "bad-token",
            "quota_base_url": "https://panel.4router.net",
        },
    ).json()
    account_id = created["id"]

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self) -> dict:
            return self._payload

    async def fake_reject(url: str, headers: dict[str, str] | None = None):
        if url.endswith("/api/status"):
            raise httpx.ConnectError("status unreachable")
        assert url == "https://panel.4router.net/api/user/self"
        assert "New-Api-User" not in (headers or {})
        return FakeResponse(200, {"success": False, "message": "无权进行此操作，access token 无效"})

    with patch("app.providers.quota_adapters.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(side_effect=fake_reject)
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        resp = client.post(f"/api/admin/accounts/{account_id}/quota", headers=auth_headers)

    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert "access token 无效" in resp.json()["message"]


def test_background_quota_refresh_includes_enabled_generic_account(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    enabled = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={
            "name": "4Router Auto",
            "provider": "openai_generic",
            "base_url": "https://4router.net/v1",
            "quota_mode": "new_api",
            "quota_token": "auto-token",
        },
    ).json()
    no_token = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={
            "name": "4Router NoToken",
            "provider": "openai_generic",
            "base_url": "https://4router.net/v1",
            "api_key": "sk-only-chat",
            "quota_mode": "new_api",
        },
    ).json()
    disabled_mode = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={
            "name": "Plain Generic",
            "provider": "openai_generic",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-plain",
        },
    ).json()

    session = get_session_factory()()
    try:
        account = session.get(UpstreamAccount, enabled["id"])
        assert account is not None
        account.quota_updated_at = utcnow() - timedelta(hours=2)
        session.commit()

        due_ids = {item.id for item in accounts_due_for_quota_refresh(session)}
        assert enabled["id"] in due_ids
        assert no_token["id"] not in due_ids
        assert disabled_mode["id"] not in due_ids

        stats = quota_account_stats(session)
        assert stats["account_count"] == 1
    finally:
        session.close()

    class FakeResponse:
        def __init__(self, payload: dict) -> None:
            self.status_code = 200
            self._payload = payload
            self.text = str(payload)

        def json(self) -> dict:
            return self._payload

    async def fake_get(url: str, headers: dict[str, str] | None = None):
        if url.endswith("/api/status"):
            return FakeResponse({"success": True, "data": {"quota_per_unit": 500000, "quota_display_type": "USD"}})
        return FakeResponse({"success": True, "data": {"quota": 1_500_000, "used_quota": 500_000}})

    with patch("app.providers.quota_adapters.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(side_effect=fake_get)
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        refreshed = asyncio.run(refresh_due_quotas())

    assert refreshed == 1
    stored = client.get(f"/api/admin/accounts/{enabled['id']}", headers=auth_headers).json()
    assert stored["quota"]["ok"] is True
    assert stored["quota"]["items"][0] == {"label": "USD", "type": "text", "value": "$3.00"}


def test_export_and_import_preserves_custom_quota_config(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={
            "name": "4Router Export",
            "provider": "openai_generic",
            "base_url": "https://4router.net/v1",
            "api_key": "sk-export",
            "quota_mode": "new_api",
            "quota_token": "sys-export-token",
            "quota_user_id": "42",
            "quota_base_url": "https://4router.net",
        },
    ).json()

    exported = client.post(
        "/api/admin/accounts/export",
        headers=auth_headers,
        json={"password": "strong-password-123"},
    )
    assert exported.status_code == 200

    client.delete(f"/api/admin/accounts/{created['id']}", headers=auth_headers)

    imported = client.post(
        "/api/admin/accounts/import",
        headers=auth_headers,
        json={"password": "strong-password-123", "payload": exported.json()},
    )
    assert imported.status_code == 200
    assert imported.json()["created"] == 1

    listed = client.get("/api/admin/accounts", headers=auth_headers).json()
    restored = next(item for item in listed if item["name"] == "4Router Export")
    assert restored["supports_quota"] is True
    assert restored["quota_mode"] == "new_api"
    assert restored["has_quota_token"] is True
    assert restored["quota_user_id"] == "42"
    assert restored["quota_base_url"] == "https://4router.net"

    revealed = client.get(f"/api/admin/accounts/{restored['id']}?reveal=1", headers=auth_headers).json()
    assert revealed["quota_token"] == "sys-export-token"


def test_right_code_quota_items_balance_and_subscriptions() -> None:
    # 实测纯按量返回
    pure = right_code_quota_items({"balance": 18.64274, "subscriptions": []})
    assert [(i.label, i.type, i.value) for i in pure] == [("USD", "text", "$18.64")]

    # 带套餐返回
    with_sub = right_code_quota_items(
        {
            "balance": 5.5,
            "subscription": {"total_quota": 60.0, "used_quota": 15.0, "remaining_quota": 45.0},
            "subscriptions": [
                {
                    "name": "Codex 月卡",
                    "expired_at": "2026-12-31T16:00:00Z",
                    "reset_today": False,
                }
            ],
        }
    )
    assert [(i.label, i.type, i.value) for i in with_sub] == [
        ("USD", "text", "$5.50"),
        ("Codex 月卡", "progress", 25.0),
        ("Codex 月卡", "text", "$15.00 / $60.00 · 到期：2026-12-31T16:00:00Z · 今日未重置"),
    ]


def test_right_code_reuses_account_api_key_and_background_refresh(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    created = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={
            "name": "Right Code Claude",
            "provider": "anthropic_generic",
            "base_url": "https://api.site",
            "api_key": "sk-rc-chat-key",
            "quota_mode": "right_code",
        },
    )
    assert created.status_code == 200
    body = created.json()
    account_id = body["id"]
    assert body["supports_quota"] is True
    assert body["quota_mode"] == "right_code"
    assert body["has_quota_token"] is False

    # 后台刷新应能识别仅配了 api_key 的 right_code 账号
    session = get_session_factory()()
    try:
        due_ids = {item.id for item in accounts_due_for_quota_refresh(session)}
        assert account_id in due_ids
    finally:
        session.close()

    calls: list[tuple[str, dict[str, str]]] = []

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self) -> dict:
            return self._payload

    async def fake_get(url: str, headers: dict[str, str] | None = None):
        calls.append((url, dict(headers or {})))
        return FakeResponse(200, {"balance": 18.64274, "subscriptions": []})

    with patch("app.providers.quota_adapters.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(side_effect=fake_get)
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        resp = client.post(f"/api/admin/accounts/{account_id}/quota", headers=auth_headers)

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["items"] == [{"label": "USD", "type": "text", "value": "$18.64"}]
    assert calls == [
        (
            "https://api.site/account/summary",
            {"Authorization": "Bearer sk-rc-chat-key", "Accept": "application/json"},
        )
    ]

    # 覆盖独立额度令牌时应优先使用额度令牌，401 返回上游 message
    client.patch(
        f"/api/admin/accounts/{account_id}",
        headers=auth_headers,
        json={"quota_token": "sk-rc-override", "quota_base_url": "https://rightapi.io/draw"},
    )
    calls.clear()

    async def fake_reject(url: str, headers: dict[str, str] | None = None):
        calls.append((url, dict(headers or {})))
        return FakeResponse(401, {"status": 401, "error": "Unauthorized", "message": "Invalid API Key"})

    with patch("app.providers.quota_adapters.httpx.AsyncClient") as client_cls:
        instance = AsyncMock()
        instance.get = AsyncMock(side_effect=fake_reject)
        instance.__aenter__.return_value = instance
        instance.__aexit__.return_value = None
        client_cls.return_value = instance
        err_resp = client.post(f"/api/admin/accounts/{account_id}/quota", headers=auth_headers)

    assert err_resp.status_code == 200
    assert err_resp.json()["ok"] is False
    assert err_resp.json()["message"] == "Invalid API Key"
    assert calls[0][0] == "https://rightapi.io/account/summary"
    assert calls[0][1]["Authorization"] == "Bearer sk-rc-override"
