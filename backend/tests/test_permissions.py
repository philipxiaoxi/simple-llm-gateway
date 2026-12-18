from __future__ import annotations

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.permissions import PAGE_ONLY_CODES, all_codes
from app.services.permission_guard import (
    EXEMPT_PATHS,
    KIND_AWARE_PREFIX,
    ROUTE_ANY_CODES,
    ROUTE_OVERRIDES,
    resolve_permission,
)

PASSWORD = "user-pass-123"


def _create_role(client: TestClient, auth: dict[str, str], name: str, permissions: list[str]) -> dict:
    response = client.post("/api/admin/roles", headers=auth, json={"name": name, "permissions": permissions})
    assert response.status_code == 201, response.text
    return response.json()


def _create_user(
    client: TestClient, auth: dict[str, str], username: str, role_id: int, password: str = PASSWORD
) -> dict:
    response = client.post(
        "/api/admin/users",
        headers=auth,
        json={"username": username, "password": password, "role_id": role_id},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _login(client: TestClient, username: str, password: str = PASSWORD) -> dict[str, str]:
    response = client.post("/api/admin/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def _has_admin_dep(route: APIRoute) -> bool:
    stack = [route.dependant]
    seen: set[int] = set()
    while stack:
        dependant = stack.pop()
        if id(dependant) in seen:
            continue
        seen.add(id(dependant))
        call = getattr(dependant, "call", None)
        if call is not None and getattr(call, "__name__", "") == "get_current_admin":
            return True
        stack.extend(dependant.dependencies)
    return False


def test_log_reader_can_list_logs(client, auth_headers) -> None:
    role = _create_role(client, auth_headers, "Log reader", ["logs:view", "logs:detail"])
    _create_user(client, auth_headers, "log-reader", role["id"])
    reader = _login(client, "log-reader")
    assert client.get("/api/admin/logs", headers=reader).status_code == 200


# ---------------------------------------------------------------- 目录与映射完整性


def test_every_admin_route_resolves_a_catalog_permission() -> None:
    from app.main import app

    known = all_codes()
    unresolved: list[tuple[str, str]] = []
    unknown: list[tuple[str, str, str]] = []
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/admin"):
            continue
        if not _has_admin_dep(route):
            continue
        if route.path in EXEMPT_PATHS or route.path.startswith(KIND_AWARE_PREFIX):
            continue
        for method in sorted(route.methods - {"HEAD"}):
            code = resolve_permission(method, route.path)
            if code is None:
                unresolved.append((method, route.path))
            elif code not in known:
                unknown.append((method, route.path, code))
    assert unresolved == [], f"以下管理接口缺少权限映射：{unresolved}"
    assert unknown == [], f"以下权限码不在目录内：{unknown}"


def test_override_codes_are_all_in_catalog() -> None:
    known = all_codes()
    stray = sorted({code for code in ROUTE_OVERRIDES.values() if code not in known})
    assert stray == []


def test_any_codes_are_all_in_catalog() -> None:
    known = all_codes()
    stray = sorted({code for codes in ROUTE_ANY_CODES.values() for code in codes if code not in known})
    assert stray == []


def test_catalog_codes_are_reachable() -> None:
    from app.main import app

    used: set[str] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/admin"):
            continue
        if not _has_admin_dep(route):
            continue
        if route.path in EXEMPT_PATHS or route.path.startswith(KIND_AWARE_PREFIX):
            continue
        for method in sorted(route.methods - {"HEAD"}):
            code = resolve_permission(method, route.path)
            if code:
                used.add(code)
    # 生成相关的权限码由按 kind 的依赖使用；benchmark:view 只控制页面入口
    kind_codes = {
        "image_gen:view",
        "image_gen:task_create",
        "image_gen:task_retry",
        "image_gen:task_delete",
        "video_gen:view",
        "video_gen:task_create",
        "video_gen:task_retry",
        "video_gen:task_delete",
    }
    unreachable = sorted(all_codes() - used - PAGE_ONLY_CODES - kind_codes)
    assert unreachable == [], f"目录里存在没有任何接口使用的权限码：{unreachable}"


# ---------------------------------------------------------------- 内置管理员角色


def test_builtin_admin_role_is_listed_and_locked(client: TestClient, auth_headers: dict[str, str]) -> None:
    roles = client.get("/api/admin/roles", headers=auth_headers).json()
    builtin = next(role for role in roles if role["builtin"])
    assert builtin["name"] == "管理员"
    assert builtin["permissions"] == ["*"]
    assert builtin["admin_count"] >= 1

    assert client.patch(
        f"/api/admin/roles/{builtin['id']}", headers=auth_headers, json={"name": "改名"}
    ).status_code == 403
    assert client.delete(f"/api/admin/roles/{builtin['id']}", headers=auth_headers).status_code == 403


def test_role_validation_and_references(client: TestClient, auth_headers: dict[str, str]) -> None:
    # 历史/未知权限码直接忽略，只保留目录内的码
    legacy = client.post(
        "/api/admin/roles",
        headers=auth_headers,
        json={"name": "带历史码", "permissions": ["accounts:nope", "logs:view"]},
    )
    assert legacy.status_code == 201, legacy.text
    assert legacy.json()["permissions"] == ["logs:view"]

    role = _create_role(client, auth_headers, "运维只读", ["logs:view"])
    _create_user(client, auth_headers, "ops-reader", role["id"])
    conflict = client.delete(f"/api/admin/roles/{role['id']}", headers=auth_headers)
    assert conflict.status_code == 409

    dup = client.post("/api/admin/roles", headers=auth_headers, json={"name": "运维只读", "permissions": []})
    assert dup.status_code == 409


# ---------------------------------------------------------------- 逐接口鉴权


def test_me_exposes_role_and_permissions(client: TestClient, auth_headers: dict[str, str]) -> None:
    me = client.get("/api/admin/me", headers=auth_headers).json()
    assert me["role"]["name"] == "管理员"
    assert me["role"]["builtin"] is True
    assert me["permissions"] == ["*"]

    role = _create_role(client, auth_headers, "记录只读", ["logs:view"])
    _create_user(client, auth_headers, "logs-reader", role["id"])
    reader = _login(client, "logs-reader")
    reader_me = client.get("/api/admin/me", headers=reader).json()
    assert reader_me["role"]["name"] == "记录只读"
    assert reader_me["permissions"] == ["logs:view"]


def test_permission_guard_denies_and_allows(client: TestClient, auth_headers: dict[str, str]) -> None:
    role = _create_role(client, auth_headers, "记录只读2", ["logs:view"])
    _create_user(client, auth_headers, "logs-reader2", role["id"])
    reader = _login(client, "logs-reader2")

    assert client.get("/api/admin/logs", headers=reader).status_code == 200

    denied = client.get("/api/admin/mcp/sites", headers=reader)
    assert denied.status_code == 403
    assert denied.json()["detail"]["error"]["permission"] == "mcp_sites:view"

    denied_write = client.post(
        "/api/admin/accounts", headers=reader, json={"name": "x", "provider": "deepseek", "api_key": "sk"}
    )
    assert denied_write.status_code == 403
    assert denied_write.json()["detail"]["error"]["permission"] == "accounts:create"


def test_role_permission_change_applies_without_relogin(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    role = _create_role(client, auth_headers, "动态权限", ["logs:view"])
    _create_user(client, auth_headers, "dynamic-user", role["id"])
    reader = _login(client, "dynamic-user")
    assert client.get("/api/admin/mcp/sites", headers=reader).status_code == 403

    patch = client.patch(
        f"/api/admin/roles/{role['id']}", headers=auth_headers, json={"permissions": ["logs:view", "mcp_sites:view"]}
    )
    assert patch.status_code == 200
    assert client.get("/api/admin/mcp/sites", headers=reader).status_code == 200


# ---------------------------------------------------------------- 防提权与保护


def test_non_admin_cannot_grant_permissions_it_lacks(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    role = _create_role(client, auth_headers, "角色管理员(受限)", ["roles:view", "roles:create", "logs:view"])
    _create_user(client, auth_headers, "role-maker", role["id"])
    maker = _login(client, "role-maker")

    escalate = client.post(
        "/api/admin/roles", headers=maker, json={"name": "越权角色", "permissions": ["accounts:delete"]}
    )
    assert escalate.status_code == 403
    assert "accounts:delete" in escalate.text

    allowed = client.post(
        "/api/admin/roles", headers=maker, json={"name": "同权角色", "permissions": ["logs:view"]}
    )
    assert allowed.status_code == 201


def test_non_admin_cannot_assign_builtin_role(client: TestClient, auth_headers: dict[str, str]) -> None:
    builtin_id = next(r["id"] for r in client.get("/api/admin/roles", headers=auth_headers).json() if r["builtin"])
    role = _create_role(client, auth_headers, "用户管理员(受限)", ["users:view", "users:create"])
    _create_user(client, auth_headers, "user-maker", role["id"])
    maker = _login(client, "user-maker")

    denied = client.post(
        "/api/admin/users",
        headers=maker,
        json={"username": "escalated", "password": PASSWORD, "role_id": builtin_id},
    )
    assert denied.status_code == 403


def test_last_admin_cannot_be_removed_or_demoted(client: TestClient, auth_headers: dict[str, str]) -> None:
    me = client.get("/api/admin/me", headers=auth_headers).json()
    admin_id = client.get("/api/admin/users", headers=auth_headers).json()[0]["id"]

    assert client.delete(f"/api/admin/users/{admin_id}", headers=auth_headers).status_code == 409

    limited = _create_role(client, auth_headers, "降级目标", ["logs:view"])
    demote = client.patch(
        f"/api/admin/users/{admin_id}", headers=auth_headers, json={"role_id": limited["id"]}
    )
    assert demote.status_code == 409
    assert me["username"]


def test_non_admin_cannot_manage_stronger_accounts(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    role = _create_role(
        client,
        auth_headers,
        "用户运维(受限)",
        [
            "users:view",
            "users:update",
            "users:delete",
            "users:reset_password",
            "users:toggle_status",
        ],
    )
    _create_user(client, auth_headers, "user-ops", role["id"])
    ops = _login(client, "user-ops")

    users = client.get("/api/admin/users", headers=auth_headers).json()
    admin_id = next(user["id"] for user in users if user["role_builtin"])

    assert client.post(
        f"/api/admin/users/{admin_id}/password", headers=ops, json={"password": "hacked-pass-1"}
    ).status_code == 403
    assert client.post(
        f"/api/admin/users/{admin_id}/status", headers=ops, json={"enabled": False}
    ).status_code == 403
    assert client.delete(f"/api/admin/users/{admin_id}", headers=ops).status_code == 403

    stronger = _create_role(client, auth_headers, "更强角色", ["users:view", "roles:view"])
    stronger_user = _create_user(client, auth_headers, "stronger-user", stronger["id"])
    assert client.post(
        f"/api/admin/users/{stronger_user['id']}/password", headers=ops, json={"password": "hacked-pass-2"}
    ).status_code == 403


def test_disabled_user_session_is_rejected(client: TestClient, auth_headers: dict[str, str]) -> None:
    role = _create_role(client, auth_headers, "待停用", ["logs:view"])
    user = _create_user(client, auth_headers, "disable-me", role["id"])
    reader = _login(client, "disable-me")
    assert client.get("/api/admin/logs", headers=reader).status_code == 200

    assert client.post(f"/api/admin/users/{user['id']}/status", headers=auth_headers, json={"enabled": False}).status_code == 200
    assert client.get("/api/admin/logs", headers=reader).status_code == 401
    assert client.post("/api/admin/login", json={"username": "disable-me", "password": PASSWORD}).status_code == 403


# ---------------------------------------------------------------- 图片 / 视频分权


def test_generation_tasks_split_by_kind(client: TestClient, auth_headers: dict[str, str]) -> None:
    role = _create_role(client, auth_headers, "只会画图", ["image_gen:view", "image_gen:task_create"])
    _create_user(client, auth_headers, "image-only", role["id"])
    painter = _login(client, "image-only")

    video = client.post(
        "/api/admin/generation/tasks",
        headers=painter,
        json={"kind": "video", "model": "m", "prompt": "p", "provider": "p"},
    )
    assert video.status_code == 403
    assert video.json()["detail"]["error"]["permission"] == "video_gen:task_create"

    image = client.post(
        "/api/admin/generation/tasks",
        headers=painter,
        json={"kind": "image", "model": "m", "prompt": "p", "provider": "p"},
    )
    assert image.status_code != 403

    tasks = client.get("/api/admin/generation/tasks", headers=painter).json()
    assert all(item["kind"] == "image" for item in tasks["items"])


# ---------------------------------------------------------------- MCP 广场按功能分权


def test_mcp_catalog_plaza_scope_follows_capability_permissions(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    role = _create_role(client, auth_headers, "广场只读", ["dashboard:view", "mcp_douyin:view"])
    _create_user(client, auth_headers, "plaza-reader", role["id"])
    reader = _login(client, "plaza-reader")

    plaza = {
        row["capability_id"]
        for row in client.get("/api/admin/mcp/catalog?scope=plaza", headers=reader).json()["items"]
    }
    assert "douyin" in plaza
    assert "knowledge" not in plaza
    assert "diagram" not in plaza

    everything = {
        row["capability_id"]
        for row in client.get("/api/admin/mcp/catalog?scope=all", headers=reader).json()["items"]
    }
    assert {"douyin", "knowledge", "diagram"} <= everything

    # 默认返回全量：MCP Key 能力绑定独立于角色权限
    default = {
        row["capability_id"]
        for row in client.get("/api/admin/mcp/catalog", headers=reader).json()["items"]
    }
    assert {"douyin", "knowledge", "diagram"} <= default

    # 资讯收集 / 图片视频生成页面权限不再带出对应 MCP 能力卡片
    page_role = _create_role(
        client,
        auth_headers,
        "页面只读",
        ["dashboard:view", "info:view", "image_gen:view", "video_gen:view"],
    )
    _create_user(client, auth_headers, "page-reader", page_role["id"])
    page_reader = _login(client, "page-reader")
    page_plaza = {
        row["capability_id"]
        for row in client.get("/api/admin/mcp/catalog?scope=plaza", headers=page_reader).json()["items"]
    }
    assert "info" not in page_plaza
    assert {"image_gen", "video_gen"}.isdisjoint(page_plaza)

    # 专属权限才控制对应能力入口
    cap_role = _create_role(
        client,
        auth_headers,
        "MCP 资讯与生成",
        ["dashboard:view", "mcp_info:view", "generation:settings"],
    )
    _create_user(client, auth_headers, "mcp-cap", cap_role["id"])
    cap_reader = _login(client, "mcp-cap")
    cap_plaza = {
        row["capability_id"]
        for row in client.get("/api/admin/mcp/catalog?scope=plaza", headers=cap_reader).json()["items"]
    }
    assert {"info", "image_gen", "video_gen"} <= cap_plaza


def _has_permission_dep(route: APIRoute) -> bool:
    stack = [route.dependant]
    seen: set[int] = set()
    while stack:
        dependant = stack.pop()
        if id(dependant) in seen:
            continue
        seen.add(id(dependant))
        call = getattr(dependant, "call", None)
        name = getattr(call, "__name__", "") if call is not None else ""
        module = getattr(call, "__module__", "") if call is not None else ""
        if name == "require_admin_permission" or (
            module == "app.services.permission_guard" and name == "dependency"
        ):
            return True
        stack.extend(dependant.dependencies)
    return False


def test_every_admin_route_has_permission_guard_attached() -> None:
    from app.main import app

    unguarded: list[tuple[str, str]] = []
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/admin"):
            continue
        if not _has_admin_dep(route):
            continue
        if route.path in EXEMPT_PATHS or route.path.startswith(KIND_AWARE_PREFIX):
            continue
        if not _has_permission_dep(route):
            for method in sorted(route.methods - {"HEAD"}):
                unguarded.append((method, route.path))
    assert unguarded == [], f"以下管理接口未挂载权限守卫：{unguarded}"


def test_agents_and_oauth_routes_enforce_permissions(client: TestClient, auth_headers: dict[str, str]) -> None:
    logs_role = _create_role(client, auth_headers, "仅记录_guard", ["logs:view"])
    _create_user(client, auth_headers, "only-logs-guard", logs_role["id"])
    logs_reader = _login(client, "only-logs-guard")

    assert client.get("/api/admin/agents", headers=logs_reader).status_code == 403
    assert client.get("/api/admin/agents/demo-agent", headers=logs_reader).status_code == 403
    assert client.post("/api/admin/agents/demo-agent/routes/r1/models", headers=logs_reader).status_code == 403
    assert client.get("/api/admin/accounts/1/oauth/start", headers=logs_reader).status_code == 403

    keys_role = _create_role(client, auth_headers, "仅Key_agents兼容", ["keys:view"])
    _create_user(client, auth_headers, "only-keys-agents", keys_role["id"])
    keys_reader = _login(client, "only-keys-agents")
    assert client.get("/api/admin/agents", headers=keys_reader).status_code == 200


def test_cross_resource_reads_and_implied_mcp_view_permissions(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    calls_role = _create_role(client, auth_headers, "仅MCP调用", ["mcp_calls:view"])
    _create_user(client, auth_headers, "mcp-calls-only", calls_role["id"])
    calls_reader = _login(client, "mcp-calls-only")
    assert client.get("/api/admin/mcp/keys", headers=calls_reader).status_code == 200

    gen_role = _create_role(client, auth_headers, "仅生成配置", ["generation:settings"])
    _create_user(client, auth_headers, "gen-settings-only", gen_role["id"])
    gen_reader = _login(client, "gen-settings-only")
    assert client.get("/api/admin/voice/polish-accounts", headers=gen_reader).status_code == 200

    bundle_role = _create_role(client, auth_headers, "仅组合包管理", ["skill_bundles:view", "skill_bundles:manage"])
    _create_user(client, auth_headers, "bundle-mgr", bundle_role["id"])
    bundle_reader = _login(client, "bundle-mgr")
    assert client.get("/api/admin/skills", headers=bundle_reader).status_code == 200

    gate_role = _create_role(client, auth_headers, "仅门禁配置", ["public_gate:update"])
    _create_user(client, auth_headers, "gate-updater", gate_role["id"])
    gate_reader = _login(client, "gate-updater")
    assert client.get("/api/admin/public-gate?scope=info", headers=gate_reader).status_code == 200

    # 配置/管理类 MCP 权限自动隐含同模块查看权限
    ext_role = _create_role(client, auth_headers, "外部MCP管理", ["mcp_external:manage"])
    _create_user(client, auth_headers, "ext-mgr", ext_role["id"])
    ext_reader = _login(client, "ext-mgr")
    assert client.get("/api/admin/mcp/external-services", headers=ext_reader).status_code == 200

    pex_role = _create_role(client, auth_headers, "Pexafy配置", ["mcp_pexafy:configure"])
    _create_user(client, auth_headers, "pex-cfg", pex_role["id"])
    pex_reader = _login(client, "pex-cfg")
    assert client.get("/api/admin/mcp/pexafy/settings", headers=pex_reader).status_code == 200

    ds_role = _create_role(client, auth_headers, "DeepSeek配置", ["mcp_deepseek:configure"])
    _create_user(client, auth_headers, "ds-cfg", ds_role["id"])
    ds_reader = _login(client, "ds-cfg")
    assert client.get("/api/admin/mcp/deepseek-web/settings", headers=ds_reader).status_code == 200
