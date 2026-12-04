import os
import sqlite3
import time
from contextlib import closing

import pytest


@pytest.fixture
def migrated(client, auth_headers):
    from app.config import get_settings

    source = get_settings().database_path
    body = '{"prompt":"' + "x" * 8192 + '"}'
    with closing(sqlite3.connect(source)) as db, db:
        db.executemany("""
            INSERT INTO request_logs (id, account_id, account_source, protocol, stream, status,
              http_status, total_tokens, latency_ms, turn_count, created_at, request_body,
              response_body, reasoning_json, request_headers)
            VALUES (?, 1, 'upstream', 'openai_chat', 0, 'success', 200, 12, 45, 3, CURRENT_TIMESTAMP,
                    ?, '{}', '{"tool":"thought"}', '{}')
        """, [(index, body) for index in range(1, 501)])
        db.execute("""
            INSERT INTO request_log_messages (id, log_id, seq, role, content_json, created_at)
            VALUES (1, 1, 0, 'user', '{"content":"hello"}', CURRENT_TIMESTAMP)
        """)
    return source


def _state(client, headers, expected, kind="release"):
    deadline = time.monotonic() + 6
    state = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/admin/logs/content-{kind}", headers=headers)
        assert response.status_code == 200, response.text
        state = response.json()
        if state["state"] == expected:
            return state
        assert state["state"] != "failed", state
        time.sleep(0.01)
    pytest.fail(f"Expected {expected}: {state}")


def test_release_requires_completed_cleanup_and_shrinks_database(client, auth_headers, migrated):
    base = "/api/admin/logs/content-release"
    assert client.post(f"{base}/start", headers=auth_headers, json={"release_confirmed": False}).status_code == 422
    assert client.post(f"{base}/start", headers=auth_headers, json={"release_confirmed": True}).status_code == 409
    assert client.get(base, headers=auth_headers).json()["state"] == "unavailable"

    client.post("/api/admin/logs/content-migration/start", headers=auth_headers).raise_for_status()
    _state(client, auth_headers, "completed", kind="migration")
    client.post("/api/admin/logs/content-cleanup/start", headers=auth_headers,
                json={"backup_confirmed": True}).raise_for_status()
    _state(client, auth_headers, "completed", kind="cleanup")

    size_before = os.path.getsize(migrated)
    started = client.post(f"{base}/start", headers=auth_headers, json={"release_confirmed": True})
    started.raise_for_status()
    assert started.json()["state"] in {"releasing", "completed"}
    done = _state(client, auth_headers, "completed")
    assert done["reusable_bytes"] > 0
    assert done["released_bytes"] == done["reusable_bytes"] or done["released_bytes"] > 0
    assert os.path.getsize(migrated) < size_before
    with closing(sqlite3.connect(migrated)) as db:
        assert db.execute("PRAGMA freelist_count").fetchone()[0] == 0
    assert client.get("/api/admin/logs/content-cleanup", headers=auth_headers).json()["reusable_bytes"] == 0
    assert client.post(f"{base}/start", headers=auth_headers, json={"release_confirmed": True}).json()["state"] == "completed"
