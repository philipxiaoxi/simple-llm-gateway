from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import SHANGHAI_TZ
from app.crypto import hash_api_key
from app.db import get_engine, get_session_factory
from app.models import RequestLog, RequestLogDailyStats, UsageIngestSource


def _create_antigravity_account(client: TestClient, auth: dict[str, str], name: str = "Agy") -> dict:
    response = client.post(
        "/api/admin/accounts",
        headers=auth,
        json={"name": name, "provider": "antigravity"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _create_source(client: TestClient, auth: dict[str, str], account_id: int) -> dict:
    response = client.post(
        f"/api/admin/accounts/{account_id}/usage-sources",
        headers=auth,
        json={"name": "家里电脑"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _iso_z(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sample_row(
    *,
    external_id: str = "agy:conv-1:2026-12-15:gemini-4-neon-high",
    session_id: str = "conv-1",
    model: str = "gemini-4-neon-high",
    calls: int = 12,
    input_tokens: int = 1000,
    output_tokens: int = 200,
    cache_read_tokens: int = 5000,
    first_at: str = "2026-12-15T15:35:04Z",
    last_at: str = "2026-12-15T18:02:11Z",
) -> dict:
    return {
        "external_id": external_id,
        "session_id": session_id,
        "model": model,
        "calls": calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "first_at": first_at,
        "last_at": last_at,
    }


def test_create_source_returns_token_once_and_stores_hash(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    account = _create_antigravity_account(client, auth_headers)
    created = _create_source(client, auth_headers, account["id"])
    token = created["token"]
    assert token.startswith("agy-")
    assert created["token_prefix"].startswith("agy-")
    assert created["enabled"] is True

    listed = client.get(f"/api/admin/accounts/{account['id']}/usage-sources", headers=auth_headers)
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["name"] == "家里电脑"
    assert "token" not in items[0]

    with get_session_factory()() as db:
        source = db.scalar(select(UsageIngestSource))
        assert source is not None
        assert source.token_hash == hash_api_key(token)
        assert source.token_hash != token

    updated = client.patch(
        f"/api/admin/accounts/{account['id']}/usage-sources/{created['id']}",
        headers=auth_headers,
        json={"name": "书房电脑", "enabled": False},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "书房电脑"
    assert updated.json()["enabled"] is False

    removed = client.delete(
        f"/api/admin/accounts/{account['id']}/usage-sources/{created['id']}",
        headers=auth_headers,
    )
    assert removed.status_code == 200
    assert client.get(f"/api/admin/accounts/{account['id']}/usage-sources", headers=auth_headers).json() == []


def test_create_source_rejects_non_antigravity_account(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    account = client.post(
        "/api/admin/accounts",
        headers=auth_headers,
        json={"name": "DS", "provider": "deepseek", "api_key": "sk-up"},
    ).json()
    response = client.post(
        f"/api/admin/accounts/{account['id']}/usage-sources",
        headers=auth_headers,
        json={"name": "x"},
    )
    assert response.status_code == 400


def test_ingest_auth_errors(client: TestClient, auth_headers: dict[str, str]) -> None:
    account = _create_antigravity_account(client, auth_headers)
    source = _create_source(client, auth_headers, account["id"])
    token = source["token"]
    payload = {"client": "test", "version": "1.0.0", "rows": []}

    assert client.post("/api/usage/ingest", json=payload).status_code == 401
    assert client.post(
        "/api/usage/ingest", json=payload, headers={"Authorization": "Bearer agy-wrong"}
    ).status_code == 401

    disable = client.patch(
        f"/api/admin/accounts/{account['id']}/usage-sources/{source['id']}",
        headers=auth_headers,
        json={"enabled": False},
    )
    assert disable.status_code == 200
    response = client.post(
        "/api/usage/ingest", json=payload, headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 401

    # 重新启用后账号改为非 Antigravity -> 403
    client.patch(
        f"/api/admin/accounts/{account['id']}/usage-sources/{source['id']}",
        headers=auth_headers,
        json={"enabled": True},
    )
    client.patch(
        f"/api/admin/accounts/{account['id']}",
        headers=auth_headers,
        json={"provider": "deepseek"},
    )
    response = client.post(
        "/api/usage/ingest", json=payload, headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 403

    # 绑定账号缺失（孤儿采集端）-> 403
    raw = get_engine().raw_connection()
    try:
        cursor = raw.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute(
            "UPDATE usage_ingest_sources SET account_id = 999999 WHERE id = ?",
            (source["id"],),
        )
        raw.commit()
        cursor.close()
    finally:
        raw.close()
    response = client.post(
        "/api/usage/ingest", json=payload, headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 403


def test_ingest_idempotent_and_fields(client: TestClient, auth_headers: dict[str, str]) -> None:
    account = _create_antigravity_account(client, auth_headers)
    source = _create_source(client, auth_headers, account["id"])
    headers = {"Authorization": f"Bearer {source['token']}"}
    now = datetime.now(UTC).replace(tzinfo=None)
    first_at = _iso_z(now - timedelta(hours=2))
    last_at = _iso_z(now - timedelta(hours=1))
    row = _sample_row(first_at=first_at, last_at=last_at)

    ping = client.get("/api/usage/ingest/ping", headers=headers)
    assert ping.status_code == 200, ping.text
    assert ping.json() == {"ok": True, "account_name": account["name"], "source_name": "家里电脑"}

    response = client.post("/api/usage/ingest", headers=headers, json={"version": "1.0.0", "rows": [row]})
    assert response.status_code == 200, response.text
    assert response.json() == {"inserted": 1, "updated": 0, "unchanged": 0, "rejected": []}

    repeated = client.post("/api/usage/ingest", headers=headers, json={"version": "1.0.0", "rows": [row]})
    assert repeated.json()["unchanged"] == 1
    assert repeated.json()["inserted"] == 0

    changed_row = {**row, "calls": 15, "input_tokens": 2000, "output_tokens": 300, "cache_read_tokens": 6000}
    updated = client.post("/api/usage/ingest", headers=headers, json={"version": "1.0.1", "rows": [changed_row]})
    assert updated.json() == {"inserted": 0, "updated": 1, "unchanged": 0, "rejected": []}

    with get_session_factory()() as db:
        log = db.scalar(select(RequestLog).where(RequestLog.external_id == row["external_id"]))
        assert log is not None
        assert log.account_id == account["id"]
        assert log.account_name == account["name"]
        assert log.api_key_id is None
        assert log.api_key_name == "采集 · 家里电脑"
        assert log.protocol == "antigravity"
        assert log.model == row["model"]
        assert log.requested_model == row["model"]
        assert log.stream is False
        assert log.status == "success"
        assert log.http_status == 200
        assert log.prompt_tokens == 8000  # 2000 非缓存输入 + 6000 缓存命中
        assert log.completion_tokens == 300
        assert log.total_tokens == 8300  # 与其他模型口径对齐，包含缓存
        assert log.cache_read_tokens == 6000
        assert log.turn_count == 15
        assert log.latency_ms == 0
        assert log.last_latency_ms is None
        assert log.session_key == row["session_id"]
        assert log.client_name == "Antigravity"
        assert log.created_at == datetime.fromisoformat(first_at.replace("Z", "+00:00")).replace(tzinfo=None)
        assert log.updated_at == datetime.fromisoformat(last_at.replace("Z", "+00:00")).replace(tzinfo=None)
        source_row = db.get(UsageIngestSource, source["id"])
        assert source_row is not None
        assert source_row.last_seen_at is not None
        assert source_row.last_client_version == "1.0.1"
        assert source_row.last_batch_rows == 1

    logs = client.get("/api/admin/logs", headers=auth_headers, params={"protocol": "antigravity"})
    assert logs.status_code == 200
    items = logs.json()["items"]
    assert len(items) == 1
    assert items[0]["external"] is True
    assert items[0]["cache_read_tokens"] == 6000
    assert items[0]["total_tokens"] == 8300

    detail = client.get(f"/api/admin/logs/{items[0]['id']}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["external"] is True
    assert detail.json()["message_count"] == 0

    too_many = [{"external_id": f"agy:c:{idx}:m"} for idx in range(2001)]
    response = client.post("/api/usage/ingest", headers=headers, json={"rows": too_many})
    assert response.status_code == 413


def test_ingest_rejects_row_belonging_to_other_account(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    account_a = _create_antigravity_account(client, auth_headers, "A")
    source_a = _create_source(client, auth_headers, account_a["id"])
    account_b = _create_antigravity_account(client, auth_headers, "B")
    source_b = _create_source(client, auth_headers, account_b["id"])
    now = datetime.now(UTC).replace(tzinfo=None)
    row = _sample_row(
        external_id="agy:conv-x:today:model-x",
        first_at=_iso_z(now - timedelta(minutes=30)),
        last_at=_iso_z(now - timedelta(minutes=20)),
    )
    first = client.post(
        "/api/usage/ingest",
        headers={"Authorization": f"Bearer {source_a['token']}"},
        json={"rows": [row]},
    )
    assert first.json()["inserted"] == 1
    second = client.post(
        "/api/usage/ingest",
        headers={"Authorization": f"Bearer {source_b['token']}"},
        json={"rows": [row]},
    )
    body = second.json()
    assert body["inserted"] == 0
    assert body["updated"] == 0
    assert body["rejected"][0]["external_id"] == row["external_id"]
    with get_session_factory()() as db:
        log = db.scalar(select(RequestLog).where(RequestLog.external_id == row["external_id"]))
        assert log is not None
        assert log.account_id == account_a["id"]

    # 无效行进入 rejected，不影响同批有效行
    invalid = {**row, "external_id": "bad-id"}
    mixed = client.post(
        "/api/usage/ingest",
        headers={"Authorization": f"Bearer {source_a['token']}"},
        json={"rows": [invalid, {**row, "external_id": "agy:conv-y:today:model-y"}]},
    )
    assert mixed.status_code == 200
    mixed_body = mixed.json()
    assert mixed_body["inserted"] == 1
    assert mixed_body["rejected"][0]["external_id"] == "bad-id"


def test_ingest_recomputes_historical_stats_and_excludes_latency(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    from app.services import dashboard_stats

    account = _create_antigravity_account(client, auth_headers)
    source = _create_source(client, auth_headers, account["id"])
    yesterday_local = (datetime.now(SHANGHAI_TZ) - timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    yesterday_utc = yesterday_local.astimezone(UTC).replace(tzinfo=None)
    day_key = yesterday_local.date().isoformat()

    with get_session_factory()() as db:
        db.add(
            RequestLog(
                account_id=account["id"],
                account_name=account["name"],
                account_source="upstream",
                api_key_name="网关 Key",
                protocol="openai_chat",
                model="gateway-model",
                stream=False,
                status="success",
                http_status=200,
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
                latency_ms=1000,
                last_latency_ms=1000,
                turn_count=1,
                created_at=yesterday_utc,
                updated_at=yesterday_utc,
            )
        )
        db.commit()

    row = _sample_row(
        external_id=f"agy:conv-hist:{day_key}:gemini-4-neon-high",
        first_at=_iso_z(yesterday_utc),
        last_at=_iso_z(yesterday_utc + timedelta(minutes=5)),
        calls=7,
        input_tokens=100,
        output_tokens=50,
        cache_read_tokens=9999,
    )
    response = client.post(
        "/api/usage/ingest",
        headers={"Authorization": f"Bearer {source['token']}"},
        json={"rows": [row]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["inserted"] == 1

    with get_session_factory()() as db:
        stats_row = db.get(RequestLogDailyStats, day_key)
        assert stats_row is not None
        assert stats_row.requests == 8
        assert stats_row.tokens == 15 + 10149
        assert stats_row.prompt_tokens == 10 + 10099
        assert stats_row.completion_tokens == 5 + 50
        assert stats_row.latency_count == 1
        assert stats_row.latency_sum == 1000
        snapshot = dashboard_stats.load_snapshot(db, 30)
        assert snapshot is not None
        assert snapshot.summary.requests == 8
        assert snapshot.summary.tokens == 10164
        assert snapshot.summary.avg_latency_ms == 1000
        assert snapshot.summary.p95_latency_ms == 1000


def test_usage_summary_and_account_delete_cleanup(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    account = _create_antigravity_account(client, auth_headers)
    source = _create_source(client, auth_headers, account["id"])
    now = datetime.now(UTC).replace(tzinfo=None)
    rows = [
        _sample_row(
            external_id="agy:c1:day1:m1",
            session_id="c1",
            model="m1",
            calls=2,
            input_tokens=100,
            output_tokens=10,
            cache_read_tokens=1000,
            first_at=_iso_z(now - timedelta(minutes=50)),
            last_at=_iso_z(now - timedelta(minutes=40)),
        ),
        _sample_row(
            external_id="agy:c2:day1:m2",
            session_id="c2",
            model="m2",
            calls=3,
            input_tokens=200,
            output_tokens=20,
            cache_read_tokens=2000,
            first_at=_iso_z(now - timedelta(minutes=30)),
            last_at=_iso_z(now - timedelta(minutes=20)),
        ),
    ]
    response = client.post(
        "/api/usage/ingest",
        headers={"Authorization": f"Bearer {source['token']}"},
        json={"rows": rows},
    )
    assert response.status_code == 200, response.text

    summary = client.get(
        f"/api/admin/accounts/{account['id']}/usage-summary",
        headers=auth_headers,
        params={"days": 30},
    )
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert body["calls"] == 5
    assert body["input_tokens"] == 3300  # (100 + 1000) + (200 + 2000)
    assert body["output_tokens"] == 30
    assert body["cache_read_tokens"] == 3000
    assert {item["model"] for item in body["models"]} == {"m1", "m2"}
    assert sum(item["calls"] for item in body["daily"]) == 5

    deleted = client.delete(f"/api/admin/accounts/{account['id']}", headers=auth_headers)
    assert deleted.status_code == 200
    with get_session_factory()() as db:
        assert db.scalar(select(UsageIngestSource).where(UsageIngestSource.account_id == account["id"])) is None
        logs = db.scalars(select(RequestLog).where(RequestLog.account_id == account["id"])).all()
        assert len(logs) == 2


def test_download_routes_expose_collector_scripts(client: TestClient) -> None:
    installer = client.get("/downloads/install-antigravity-collector.ps1")
    assert installer.status_code == 200
    assert "AgyUsageCollector" in installer.text
    collector = client.get("/downloads/antigravity-usage-collector.py")
    assert collector.status_code == 200
    assert "antigravity-usage-collector" in collector.text
    assert client.get("/downloads/unknown.txt").status_code == 404


def test_legacy_import_rows_migration_includes_cache(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    from sqlalchemy import text

    from app.db import _migrate_antigravity_usage_cache_in_prompt

    account = _create_antigravity_account(client, auth_headers)
    now = datetime.now(UTC).replace(tzinfo=None)
    with get_session_factory()() as db:
        db.add(
            RequestLog(
                account_id=account["id"],
                account_name=account["name"],
                account_source="upstream",
                api_key_name="采集 · 旧",
                protocol="antigravity",
                model="legacy-model",
                stream=False,
                status="success",
                http_status=200,
                prompt_tokens=100,
                completion_tokens=10,
                total_tokens=110,
                cache_read_tokens=500,
                turn_count=1,
                latency_ms=0,
                external_id="agy:legacy:2026-12-15:legacy-model",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    engine = get_engine()
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM app_migrations WHERE key = :key"), {"key": "antigravity_cache_in_prompt_v1"})
    _migrate_antigravity_usage_cache_in_prompt(engine)
    _migrate_antigravity_usage_cache_in_prompt(engine)  # 幂等，不重复累加
    with get_session_factory()() as db:
        row = db.scalar(select(RequestLog).where(RequestLog.external_id == "agy:legacy:2026-12-15:legacy-model"))
        assert row is not None
        assert row.prompt_tokens == 600
        assert row.total_tokens == 610
        assert row.cache_read_tokens == 500


def test_unknown_source_endpoints_require_accounts_permission(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    account = _create_antigravity_account(client, auth_headers)
    role = client.post(
        "/api/admin/roles",
        headers=auth_headers,
        json={"name": "账号只读", "permissions": ["accounts:view"]},
    ).json()
    client.post(
        "/api/admin/users",
        headers=auth_headers,
        json={"username": "viewer", "password": "viewer-pass-123", "role_id": role["id"]},
    )
    login = client.post("/api/admin/login", json={"username": "viewer", "password": "viewer-pass-123"})
    viewer = {"Authorization": f"Bearer {login.json()['token']}"}

    assert client.get(
        f"/api/admin/accounts/{account['id']}/usage-sources", headers=viewer
    ).status_code == 200
    assert client.get(
        f"/api/admin/accounts/{account['id']}/usage-summary", headers=viewer
    ).status_code == 200
    denied = client.post(
        f"/api/admin/accounts/{account['id']}/usage-sources",
        headers=viewer,
        json={"name": "x"},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["error"]["permission"] == "accounts:update"
