from __future__ import annotations

from fastapi.testclient import TestClient

from tests.test_permissions import PASSWORD, _create_role, _create_user, _login


def test_theme_defaults_to_system(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = client.get("/api/admin/me/preferences", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"theme": "system", "mcp_favorites": [], "nav_favorites": []}


def test_theme_saved_and_returned(client: TestClient, auth_headers: dict[str, str]) -> None:
    saved = client.put("/api/admin/me/preferences", headers=auth_headers, json={"theme": "light", "mcp_favorites": [], "nav_favorites": []})
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"theme": "light", "mcp_favorites": [], "nav_favorites": []}

    fetched = client.get("/api/admin/me/preferences", headers=auth_headers)
    assert fetched.json() == {"theme": "light", "mcp_favorites": [], "nav_favorites": []}

    # 同账号再次登录后仍然是保存的值
    token = client.post("/api/admin/login", json={"username": "admin", "password": "admin123"}).json()["token"]
    again = client.get("/api/admin/me/preferences", headers={"Authorization": f"Bearer {token}"})
    assert again.json() == {"theme": "light", "mcp_favorites": [], "nav_favorites": []}

    updated = client.put("/api/admin/me/preferences", headers=auth_headers, json={"theme": "dark", "mcp_favorites": [], "nav_favorites": []})
    assert updated.json() == {"theme": "dark", "mcp_favorites": [], "nav_favorites": []}


def test_theme_normalized_and_rejects_unknown(client: TestClient, auth_headers: dict[str, str]) -> None:
    upper = client.put("/api/admin/me/preferences", headers=auth_headers, json={"theme": " LIGHT "})
    assert upper.status_code == 200, upper.text
    assert upper.json() == {"theme": "light", "mcp_favorites": [], "nav_favorites": []}

    bad = client.put("/api/admin/me/preferences", headers=auth_headers, json={"theme": "auto"})
    assert bad.status_code == 422

    # 允许空更新：未传的字段保持原值
    missing = client.put("/api/admin/me/preferences", headers=auth_headers, json={})
    assert missing.status_code == 200
    assert missing.json() == {"theme": "light", "mcp_favorites": [], "nav_favorites": []}


def test_mcp_favorites_saved_without_touching_theme(client: TestClient, auth_headers: dict[str, str]) -> None:
    client.put("/api/admin/me/preferences", headers=auth_headers, json={"theme": "dark"})
    saved = client.put(
        "/api/admin/me/preferences",
        headers=auth_headers,
        json={"mcp_favorites": ["knowledge", "docparse", "knowledge", " "]},
    )
    assert saved.status_code == 200, saved.text
    # 去重、去空白，主题不受影响
    assert saved.json() == {"theme": "dark", "mcp_favorites": ["knowledge", "docparse"], "nav_favorites": []}

    # 只改主题不会清掉收藏
    client.put("/api/admin/me/preferences", headers=auth_headers, json={"theme": "light"})
    fetched = client.get("/api/admin/me/preferences", headers=auth_headers)
    assert fetched.json() == {"theme": "light", "mcp_favorites": ["knowledge", "docparse"], "nav_favorites": []}


def test_theme_is_per_account(client: TestClient, auth_headers: dict[str, str]) -> None:
    client.put("/api/admin/me/preferences", headers=auth_headers, json={"theme": "dark", "mcp_favorites": [], "nav_favorites": []})

    role = _create_role(client, auth_headers, "只读概览", ["dashboard:view"])
    _create_user(client, auth_headers, "theme-reader", role["id"])
    reader = _login(client, "theme-reader", PASSWORD)

    assert client.get("/api/admin/me/preferences", headers=reader).json() == {"theme": "system", "mcp_favorites": [], "nav_favorites": []}

    reader_saved = client.put("/api/admin/me/preferences", headers=reader, json={"theme": "light", "mcp_favorites": [], "nav_favorites": []})
    assert reader_saved.status_code == 200, reader_saved.text
    assert client.get("/api/admin/me/preferences", headers=auth_headers).json() == {"theme": "dark", "mcp_favorites": [], "nav_favorites": []}


def test_nav_favorites_saved_independently(client: TestClient, auth_headers: dict[str, str]) -> None:
    saved = client.put(
        "/api/admin/me/preferences",
        headers=auth_headers,
        json={"nav_favorites": ["/accounts", "/keys", "/accounts", "not-a-path"]},
    )
    assert saved.status_code == 200, saved.text
    # 只保留以 / 开头的路径并去重
    assert saved.json() == {"theme": "system", "mcp_favorites": [], "nav_favorites": ["/accounts", "/keys"]}

    client.put(
        "/api/admin/me/preferences",
        headers=auth_headers,
        json={"mcp_favorites": ["knowledge"]},
    )
    fetched = client.get("/api/admin/me/preferences", headers=auth_headers).json()
    # 两套收藏互不影响
    assert fetched["nav_favorites"] == ["/accounts", "/keys"]
    assert fetched["mcp_favorites"] == ["knowledge"]
