from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _empty_model_catalog(monkeypatch) -> None:
    from app.services.model_caps import CatalogIndex, reset_catalog_cache

    reset_catalog_cache()
    from app.services.job_settings import reset_job_settings
    from app.services.jobs import reset_jobs
    from app.services.read_cache import reset_read_caches

    reset_job_settings()
    reset_jobs()
    reset_read_caches()
    empty = CatalogIndex()
    monkeypatch.setattr("app.services.model_caps.load_catalog_index", lambda force=False: empty)
    monkeypatch.setattr("app.providers.base.load_catalog_index", lambda force=False: empty)
    monkeypatch.setattr("app.services.model_caps._fetch_models_dev", lambda: None)


@pytest.fixture()
def request_content_capture(request: pytest.FixtureRequest) -> bool | None:
    return getattr(request, "param", None)


@pytest.fixture()
def wait_for_log_content() -> Callable[[], None]:
    from app.services.log_content import _queue

    def wait() -> None:
        # Use Queue.join's completion condition with a timeout for failed workers.
        with _queue.all_tasks_done:
            assert _queue.all_tasks_done.wait_for(lambda: _queue.unfinished_tasks == 0, timeout=5), (
                "Request content worker did not drain the queue"
            )

    return wait


@pytest.fixture()
def client(tmp_path, monkeypatch, request_content_capture) -> TestClient:
    monkeypatch.setenv("APP_SECRET_KEY", "unit-test-secret-key")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin123")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "gateway.db"))
    monkeypatch.setenv("APP_BASE_URL", "http://testserver")
    monkeypatch.setenv("LOCAL_AGENT_TOKEN", "unit-test-local-agent-token")
    monkeypatch.setenv("MCP_CHROMA_PATH", str(tmp_path / "chroma"))
    monkeypatch.delenv("OIDC_CLIENT_SECRET", raising=False)
    if request_content_capture is None:
        monkeypatch.delenv("REQUEST_CONTENT_CAPTURE_ENABLED", raising=False)
    else:
        monkeypatch.setenv("REQUEST_CONTENT_CAPTURE_ENABLED", str(request_content_capture).lower())

    from app.config import reset_settings
    from app.db import reset_db_runtime
    from app.login_gate import login_gate
    from app.routers.usage_ingest import ingest_gate
    from app.services.gateway_rate_limit import clear_gateway_key_cache, gateway_limiter

    reset_settings()
    reset_db_runtime()
    login_gate.reset()
    ingest_gate.reset()
    gateway_limiter.reset()
    clear_gateway_key_cache()

    from app.services.chroma_store import reset_chroma_client_cache
    from app.services.embedding import FakeEmbeddingClient, set_embedding_client
    from app.services.job_settings import reset_job_settings
    from app.services.jobs import reset_jobs
    from app.services.model_caps import reset_catalog_cache
    from app.services.oidc import reset_oidc_caches
    from app.services.read_cache import reset_read_caches

    reset_job_settings()
    reset_jobs()
    reset_catalog_cache()
    reset_chroma_client_cache()
    reset_oidc_caches()
    reset_read_caches()
    set_embedding_client(FakeEmbeddingClient(dimensions=32))

    monkeypatch.setattr("app.services.jobs.start_job_loops", lambda: [])
    from app.db import init_db
    from app.main import app
    from app.offline import jobs as offline_jobs
    from app.seed import seed_admin, seed_skill_categories

    monkeypatch.setattr("app.main.start_job_loops", lambda: [])
    # 离线缓存 worker 不在测试里跑，交由用例显式调用 process_job_now
    offline_jobs.reset_offline_job_workers()
    monkeypatch.setattr("app.main.start_offline_job_workers", lambda: [])

    init_db()
    seed_admin()
    seed_skill_categories()
    with TestClient(app) as test_client:
        yield test_client

    set_embedding_client(None)
    reset_chroma_client_cache()
    reset_db_runtime()
    reset_settings()


@pytest.fixture()
def auth_headers(client: TestClient) -> dict[str, str]:
    response = client.post("/api/admin/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    token = response.json()["token"]
    return {"Authorization": f"Bearer {token}"}
