from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

TEST_CLIENT_ID = "test-client-id.apps.googleusercontent.com"
TEST_CLIENT_SECRET = "test-client-secret"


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


def test_quota_only_account_blocks_legacy_and_new_model_access(client: TestClient, auth_headers: dict[str, str]) -> None:
    from app.db import get_session_factory
    from app.models import UpstreamAccount

    account = client.post(
        "/api/admin/accounts", headers=auth_headers,
        json={"name": "Old Gemini", "provider": "openai_generic", "api_key": "legacy-token"},
    ).json()
    key = client.post(
        "/api/admin/keys", headers=auth_headers,
        json={"name": "Old key", "account_id": account["id"]},
    ).json()
    # Represent a previously bound account with a cached model catalog.
    with get_session_factory()() as db:
        row = db.get(UpstreamAccount, account["id"])
        row.provider = "antigravity"
        row.auth_type = "oauth"
        row.models_json = '["gemini-legacy"]'
        db.commit()

    account_url = f"/api/admin/accounts/{account['id']}"
    detail = client.get(account_url, headers=auth_headers).json()
    assert detail["quota_only"] is True
    assert detail["models"] == []
    embedding_accounts = client.get("/api/admin/mcp/knowledge/embedding-accounts", headers=auth_headers)
    assert embedding_accounts.status_code == 200, embedding_accounts.text
    assert account["id"] not in {item["id"] for item in embedding_accounts.json()}
    polish_accounts = client.get("/api/admin/voice/polish-accounts", headers=auth_headers)
    assert polish_accounts.status_code == 200, polish_accounts.text
    assert account["id"] not in {item["id"] for item in polish_accounts.json()["items"]}
    for action in ("probe", "models", "models/custom"):
        response = client.post(f"{account_url}/{action}", headers=auth_headers, json={"id": "gemini-legacy"})
        assert response.status_code == 403, response.text

    response = client.post(
        "/api/admin/keys", headers=auth_headers,
        json={"name": "New key", "account_id": account["id"]},
    )
    assert response.status_code == 400, response.text

    headers = {"Authorization": f"Bearer {key['key']}"}
    for path in ("chat/completions", "responses", "messages"):
        response = client.post(f"/v1/{path}", headers=headers, json={"model": "gemini-legacy"})
        assert response.status_code == 403, response.text
        assert "仅支持查看额度" in response.text

    with patch("app.services.gemini_oauth.resolve_project", AsyncMock(return_value="projects/p")), patch(
        "app.services.gemini_oauth.fetch_quota_summary",
        AsyncMock(return_value={"buckets": [{"window": "5h", "remainingFraction": 0.75}]}),
    ):
        quota = client.post(f"{account_url}/quota", headers=auth_headers)
    assert quota.status_code == 200, quota.text
    assert quota.json()["items"] == [{"label": "5 小时额度", "type": "progress", "value": 25.0}]


def test_quota_only_account_is_excluded_from_mixed_key_catalog() -> None:
    from app.models import ApiKey, ApiKeyAccount, UpstreamAccount
    from app.services.key_models import public_model_ids

    google = UpstreamAccount(id=1, provider="antigravity", status="active", models_json='["gemini-legacy"]')
    deepseek = UpstreamAccount(id=2, provider="deepseek", status="active", models_json='["deepseek-chat"]')
    key = ApiKey(account=google, account_links=[
        ApiKeyAccount(account=google, sort_order=0),
        ApiKeyAccount(account=deepseek, sort_order=1),
    ])
    assert public_model_ids(key) == ["deepseek-chat"]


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
            patch("app.providers.antigravity.object_session", return_value=None),
            patch("app.services.gemini_oauth.resolve_project", AsyncMock(return_value="projects/p")),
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
