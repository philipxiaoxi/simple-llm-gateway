from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.services.oidc import BACKCHANNEL_LOGOUT_EVENT, OIDC_BIND_COOKIE, OIDC_EXCHANGE_COOKIE, OIDC_TX_COOKIE

ISSUER = "https://nav.void888.top"
CLIENT_ID = "op_91638d1043c8d197536f"
CLIENT_SECRET = "test-oidc-client-secret-value"


def _make_rsa_jwk(kid: str = "test-key-1"):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public_key))
    jwk_dict["kid"] = kid
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    return private_key, {"keys": [jwk_dict]}


def _sign_rs256(private_key, claims: dict, kid: str = "test-key-1") -> str:
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": kid})


class FakeIdP:
    def __init__(self) -> None:
        self.private_key, self.jwks = _make_rsa_jwk("kid-main")
        self.discovery = {
            "issuer": ISSUER,
            "authorization_endpoint": f"{ISSUER}/oauth2/authorize",
            "token_endpoint": f"{ISSUER}/oauth2/token",
            "userinfo_endpoint": f"{ISSUER}/oauth2/userinfo",
            "end_session_endpoint": f"{ISSUER}/oauth2/logout",
            "jwks_uri": f"{ISSUER}/.well-known/jwks.json",
            "backchannel_logout_supported": True,
        }
        self.next_token_response: dict = {}
        self.refresh_responses: list[tuple[int, dict]] = []
        self.seen_token_forms: list[dict[str, str]] = []

    def make_id_token(
        self,
        *,
        sub: str = "1",
        nonce: str | None = None,
        username: str = "admin",
        name: str = "xiaoxi",
        email: str = "xiaoxi@void888.top",
        role: str = "admin",
        sid: str | None = "idp-sid-1",
        aud: str = CLIENT_ID,
        iss: str = ISSUER,
        exp_offset: int = 3600,
    ) -> str:
        now = int(time.time())
        claims: dict = {
            "iss": iss,
            "sub": sub,
            "aud": aud,
            "iat": now,
            "exp": now + exp_offset,
            "preferred_username": username,
            "name": name,
            "nickname": name,
            "email": email,
            "email_verified": True,
            "role": role,
            "groups": [role],
        }
        if nonce is not None:
            claims["nonce"] = nonce
        if sid is not None:
            claims["sid"] = sid
        return _sign_rs256(self.private_key, claims, kid="kid-main")

    def make_logout_token(
        self,
        *,
        sub: str | None = "1",
        sid: str | None = None,
        include_events: bool = True,
        include_nonce: bool = False,
        aud: str = CLIENT_ID,
        iss: str = ISSUER,
    ) -> str:
        now = int(time.time())
        claims: dict = {
            "iss": iss,
            "aud": aud,
            "iat": now,
            "exp": now + 300,
            "jti": f"jti-{now}",
        }
        if sub is not None:
            claims["sub"] = sub
        if sid is not None:
            claims["sid"] = sid
        if include_events:
            claims["events"] = {BACKCHANNEL_LOGOUT_EVENT: {}}
        if include_nonce:
            claims["nonce"] = "forbidden-nonce"
        return _sign_rs256(self.private_key, claims, kid="kid-main")


@pytest.fixture()
def oidc_env(client: TestClient, monkeypatch):
    monkeypatch.setenv("OIDC_ENABLED", "true")
    monkeypatch.setenv("OIDC_AUTO_LOGIN", "true")
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("OIDC_CLIENT_SECRET", CLIENT_SECRET)

    from app.config import reset_settings
    from app.services.oidc import reset_oidc_caches

    reset_settings()
    reset_oidc_caches()

    idp = FakeIdP()

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return httpx.Response(200, json=idp.discovery)
        if url == f"{ISSUER}/.well-known/jwks.json":
            return httpx.Response(200, json=idp.jwks)
        if url == f"{ISSUER}/oauth2/token":
            parsed = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            idp.seen_token_forms.append(parsed)
            if parsed.get("grant_type") == "refresh_token":
                if idp.refresh_responses:
                    status_code, body = idp.refresh_responses.pop(0)
                    return httpx.Response(status_code, json=body)
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json=idp.next_token_response)
        if url == f"{ISSUER}/oauth2/userinfo":
            return httpx.Response(200, json={"sub": "1", "preferred_username": "admin"})
        return httpx.Response(404, json={"error": "not_found"})

    transport = httpx.MockTransport(_handler)
    real_async_client = httpx.AsyncClient

    def _patched_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.services.oidc.httpx.AsyncClient", _patched_async_client)
    yield client, idp
    reset_oidc_caches()
    reset_settings()


def _start_login(client: TestClient, *, headers: dict[str, str] | None = None, next_path: str = "/"):
    resp = client.get(
        "/api/auth/oidc/login",
        params={"next": next_path},
        headers=headers or {},
        follow_redirects=False,
    )
    assert resp.status_code == 302, resp.text
    location = resp.headers["location"]
    parsed = urlparse(location)
    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    return resp, parsed, params


def test_oidc_disabled_without_client_secret(client: TestClient) -> None:
    resp = client.get("/api/auth/oidc/config")
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False
    assert resp.json()["auto_login"] is False


def test_oidc_login_pkce_s256_and_multi_domain_redirect_uri(oidc_env) -> None:
    client, _ = oidc_env
    cfg = client.get("/api/auth/oidc/config")
    assert cfg.status_code == 200
    assert cfg.json()["enabled"] is True
    assert cfg.json()["auto_login"] is True

    # 1. 标准 443 域名
    resp, parsed, params = _start_login(
        client,
        headers={"Host": "xapi.void888.top", "X-Forwarded-Proto": "https"},
        next_path="/accounts",
    )
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == f"{ISSUER}/oauth2/authorize"
    assert params["client_id"] == CLIENT_ID
    assert params["redirect_uri"] == "https://xapi.void888.top/api/auth/oidc/callback"
    assert params["code_challenge_method"] == "S256"
    assert params["scope"] == "openid profile email"
    assert params["state"]
    assert params["nonce"]
    assert OIDC_TX_COOKIE in resp.cookies

    # 2. 非标端口域名（即便 nginx $host 剥离了 :344 也能按 allowlist 精准匹配）
    _, _, params2 = _start_login(
        client,
        headers={"Host": "xapi.xiaotao2333.top", "X-Forwarded-Proto": "https"},
    )
    assert params2["redirect_uri"] == "https://xapi.xiaotao2333.top:344/api/auth/oidc/callback"

    # 3. 伪造 Host 不能注入未注册回调（防 Open Redirect）
    _, _, params3 = _start_login(
        client,
        headers={"Host": "evil.attacker.invalid", "X-Forwarded-Proto": "https"},
    )
    assert params3["redirect_uri"] == "https://xapi.void888.top/api/auth/oidc/callback"


def test_oidc_callback_enforces_csrf_cookie_and_prevents_replay(oidc_env) -> None:
    client, idp = oidc_env
    _, _, params = _start_login(client)
    idp.next_token_response = {
        "id_token": idp.make_id_token(sub="sub-csrf", nonce=params["nonce"]),
        "access_token": "at-1",
    }

    # 清除 tx Cookie 后回调必须被 CSRF 拦截
    client.cookies.delete(OIDC_TX_COOKIE)
    bad = client.get(
        "/api/auth/oidc/callback",
        params={"code": "auth-code-1", "state": params["state"]},
        follow_redirects=False,
    )
    assert bad.status_code == 302
    assert "oidc_error=csrf_mismatch" in bad.headers["location"]

    # 重放同一个 state 必须被拒绝
    replay = client.get(
        "/api/auth/oidc/callback",
        params={"code": "auth-code-1", "state": params["state"]},
        follow_redirects=False,
    )
    assert replay.status_code == 302
    assert "oidc_error=invalid_state" in replay.headers["location"]


def test_oidc_access_denied_redirects_friendly_without_loop(oidc_env) -> None:
    client, _ = oidc_env
    _, _, params = _start_login(client)
    resp = client.get(
        "/api/auth/oidc/callback",
        params={"error": "access_denied", "error_description": "role not allowed", "state": params["state"]},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("/login?")
    assert "oidc_error=access_denied" in resp.headers["location"]


def test_oidc_prompt_none_silent_login_and_prompt_login(oidc_env) -> None:
    client, _ = oidc_env
    # 1. prompt=none 透传到 IdP 授权端点
    resp_silent = client.get(
        "/api/auth/oidc/login",
        params={"prompt": "none", "next": "/accounts"},
        follow_redirects=False,
    )
    assert resp_silent.status_code == 302
    params_silent = {k: v[0] for k, v in parse_qs(urlparse(resp_silent.headers["location"]).query).items()}
    assert params_silent["prompt"] == "none"

    # IdP 静默检测返回 login_required 时，应回到 /login?silent_checked=1&next=... 且不展示错误条
    cb_silent = client.get(
        "/api/auth/oidc/callback",
        params={
            "error": "login_required",
            "error_description": "User is not authenticated",
            "state": params_silent["state"],
        },
        follow_redirects=False,
    )
    assert cb_silent.status_code == 302
    assert cb_silent.headers.get("cache-control") == "no-store"
    loc = cb_silent.headers["location"]
    assert loc.startswith("/login?")
    cb_query = {k: v[0] for k, v in parse_qs(urlparse(loc).query).items()}
    assert cb_query.get("silent_checked") == "1"
    assert cb_query.get("next") == "/accounts"
    assert "oidc_error" not in cb_query

    # 2. prompt=login 透传到 IdP 授权端点
    resp_relogin = client.get(
        "/api/auth/oidc/login",
        params={"prompt": "login"},
        follow_redirects=False,
    )
    assert resp_relogin.status_code == 302
    params_relogin = {k: v[0] for k, v in parse_qs(urlparse(resp_relogin.headers["location"]).query).items()}
    assert params_relogin["prompt"] == "login"

    # 3. prompt=none 与其他值混用时按 OIDC Core 1.0 拒绝（invalid_request）
    resp_bad = client.get(
        "/api/auth/oidc/login",
        params={"prompt": "none login"},
        follow_redirects=False,
    )
    assert resp_bad.status_code == 302
    assert "oidc_error=invalid_request" in resp_bad.headers["location"]


def test_oidc_first_login_forbids_auto_bind_and_requires_explicit_bind_page(oidc_env) -> None:
    """核心强制项：即便 preferred_username 与本地 admin 同名，首次登录也绝不自动绑定。"""
    client, idp = oidc_env
    _, _, params = _start_login(client, next_path="/keys")

    id_token = idp.make_id_token(
        sub="1",
        nonce=params["nonce"],
        username="admin",  # 故意与本地管理员同名！
        name="xiaoxi",
        email="xiaoxi@void888.top",
        role="admin",
    )
    idp.next_token_response = {
        "id_token": id_token,
        "access_token": "at-first",
        "refresh_token": "rt-first",
        "expires_in": 3600,
    }

    cb = client.get(
        "/api/auth/oidc/callback",
        params={"code": "code-first", "state": params["state"]},
        follow_redirects=False,
    )
    assert cb.status_code == 302
    # 必须跳转至专用账号绑定页，而不是直接登录
    assert cb.headers["location"] == "/auth/oidc/bind"
    assert OIDC_BIND_COOKIE in cb.cookies

    # 验证 token 端点确实携带了合法的 PKCE code_verifier
    last_form = idp.seen_token_forms[-1]
    assert last_form["client_secret"] == CLIENT_SECRET
    verifier = last_form["code_verifier"]
    expected_challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert expected_challenge == params["code_challenge"]

    # 查看待绑定身份信息（不泄露 id_token）
    pending = client.get("/api/auth/oidc/bind/pending")
    assert pending.status_code == 200
    pending_json = pending.json()
    assert pending_json["username"] == "admin"
    assert pending_json["email"] == "xiaoxi@void888.top"
    assert "id_token" not in pending_json

    # 输错密码不能绑定
    wrong = client.post("/api/auth/oidc/bind", json={"username": "admin", "password": "wrong-password"})
    assert wrong.status_code == 401

    # 输入正确本地账号密码完成显式绑定
    bound = client.post("/api/auth/oidc/bind", json={"username": "admin", "password": "admin123"})
    assert bound.status_code == 200, bound.text
    body = bound.json()
    assert body["username"] == "admin"
    assert body["next_path"] == "/keys"
    assert body["oidc_session"] is True
    token = body["token"]

    # 待绑定票据一次性消费，重放提交必须失败
    replay_bind = client.post("/api/auth/oidc/bind", json={"username": "admin", "password": "admin123"})
    assert replay_bind.status_code == 401

    # 验证本地会话有效期默认对齐为 24 小时
    decoded = jwt.decode(token, "unit-test-secret-key", algorithms=["HS256"])
    ttl_seconds = decoded["exp"] - int(datetime.now(UTC).timestamp())
    assert 23 * 3600 < ttl_seconds <= 24 * 3600 + 60

    # 已绑定用户访问 /api/admin/me 和 /api/admin/me/oidc 正常
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/admin/me", headers=headers).status_code == 200
    status_resp = client.get("/api/admin/me/oidc", headers=headers)
    assert status_resp.status_code == 200
    assert status_resp.json()["bound"] is True
    assert status_resp.json()["binding"]["oidc_sub"] == "1"

    # 再次 OIDC 登录同一 (issuer, sub) 时，直接免绑自动登录
    _, _, params2 = _start_login(client, next_path="/logs")
    idp.next_token_response = {
        "id_token": idp.make_id_token(sub="1", nonce=params2["nonce"], sid="idp-sid-2"),
        "access_token": "at-second",
        "refresh_token": "rt-second",
    }
    cb2 = client.get(
        "/api/auth/oidc/callback",
        params={"code": "code-second", "state": params2["state"]},
        follow_redirects=False,
    )
    assert cb2.status_code == 302
    assert cb2.headers["location"] == "/auth/oidc/complete?next=%2Flogs"
    assert OIDC_EXCHANGE_COOKIE in cb2.cookies

    exchanged = client.post("/api/auth/oidc/exchange")
    assert exchanged.status_code == 200
    assert exchanged.json()["username"] == "admin"
    assert exchanged.json()["next_path"] == "/logs"
    # 一次性换票码不能重复使用
    assert client.post("/api/auth/oidc/exchange").status_code == 401


def test_oidc_unique_binding_constraints_prevent_duplicate_bind(oidc_env) -> None:
    client, idp = oidc_env
    # 先把 sub="1" 绑定到 admin
    _, _, params = _start_login(client)
    idp.next_token_response = {"id_token": idp.make_id_token(sub="1", nonce=params["nonce"])}
    assert client.get("/api/auth/oidc/callback", params={"code": "c1", "state": params["state"]}, follow_redirects=False).headers["location"] == "/auth/oidc/bind"
    assert client.post("/api/auth/oidc/bind", json={"username": "admin", "password": "admin123"}).status_code == 200

    # 另一个 OIDC sub="2" 尝试绑定同一个本地账号 admin 必须返回 409
    _, _, params2 = _start_login(client)
    idp.next_token_response = {"id_token": idp.make_id_token(sub="2", nonce=params2["nonce"], username="bob", email="bob@void888.top")}
    assert client.get("/api/auth/oidc/callback", params={"code": "c2", "state": params2["state"]}, follow_redirects=False).headers["location"] == "/auth/oidc/bind"
    dup = client.post("/api/auth/oidc/bind", json={"username": "admin", "password": "admin123"})
    assert dup.status_code == 409


def test_oidc_bidirectional_logout_and_backchannel_logout_validation(oidc_env) -> None:
    client, idp = oidc_env
    # 绑定并登录
    _, _, params = _start_login(client)
    id_token = idp.make_id_token(sub="1", nonce=params["nonce"], sid="sid-live")
    idp.next_token_response = {"id_token": id_token, "access_token": "at", "refresh_token": "rt"}
    client.get("/api/auth/oidc/callback", params={"code": "c1", "state": params["state"]}, follow_redirects=False)
    token = client.post("/api/auth/oidc/bind", json={"username": "admin", "password": "admin123"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/admin/me", headers=headers).status_code == 200

    # Back-Channel Logout 1.0 严格校验：含 nonce 必须拒绝
    bad_nonce = client.post(
        "/api/auth/oidc/backchannel-logout",
        data={"logout_token": idp.make_logout_token(sub="1", include_nonce=True)},
    )
    assert bad_nonce.status_code == 400
    assert bad_nonce.headers.get("cache-control") == "no-store"

    # 缺少 events 必须拒绝
    bad_events = client.post(
        "/api/auth/oidc/backchannel-logout",
        data={"logout_token": idp.make_logout_token(sub="1", include_events=False)},
    )
    assert bad_events.status_code == 400

    # 合法 logout_token 立即使本地会话失效
    ok_bcl = client.post(
        "/api/auth/oidc/backchannel-logout",
        data={"logout_token": idp.make_logout_token(sub="1")},
    )
    assert ok_bcl.status_code == 200
    assert ok_bcl.headers.get("cache-control") == "no-store"
    # 原 JWT 立刻被踢出
    assert client.get("/api/admin/me", headers=headers).status_code == 401

    # 重新登录后测试业务侧主动退出 -> 返回带 id_token_hint 的 IdP 登出地址并作废本地会话
    # 使用 https://xapi.void888.top 验证 Secure Cookie 与多域名 logout 回跳地址
    login_https = client.get(
        "https://xapi.void888.top/api/auth/oidc/login",
        headers={"X-Forwarded-Proto": "https"},
        follow_redirects=False,
    )
    assert login_https.status_code == 302
    assert "secure" in login_https.headers["set-cookie"].lower()
    assert "httponly" in login_https.headers["set-cookie"].lower()
    params2 = {k: v[0] for k, v in parse_qs(urlparse(login_https.headers["location"]).query).items()}
    id_token2 = idp.make_id_token(sub="1", nonce=params2["nonce"], sid="sid-live-2")
    idp.next_token_response = {"id_token": id_token2, "access_token": "at2", "refresh_token": "rt2"}
    cb_https = client.get(
        "https://xapi.void888.top/api/auth/oidc/callback",
        params={"code": "c2", "state": params2["state"]},
        headers={"X-Forwarded-Proto": "https"},
        follow_redirects=False,
    )
    assert cb_https.status_code == 302
    assert cb_https.headers["location"].startswith("/auth/oidc/complete")
    exchanged2 = client.post(
        "https://xapi.void888.top/api/auth/oidc/exchange",
        headers={"X-Forwarded-Proto": "https"},
    )
    assert exchanged2.status_code == 200, exchanged2.text
    token2 = exchanged2.json()["token"]
    headers2 = {"Authorization": f"Bearer {token2}", "X-Forwarded-Proto": "https"}
    assert client.get("https://xapi.void888.top/api/admin/me", headers=headers2).status_code == 200

    logout_resp = client.post("https://xapi.void888.top/api/auth/oidc/logout", headers=headers2)
    assert logout_resp.status_code == 200
    logout_url = logout_resp.json()["logout_url"]
    assert logout_url.startswith(f"{ISSUER}/oauth2/logout?")
    q = parse_qs(urlparse(logout_url).query)
    assert q["id_token_hint"][0] == id_token2
    assert q["post_logout_redirect_uri"][0] == "https://xapi.void888.top/login?logged_out=1"
    # 退出后旧 JWT 立即失效
    assert client.get("https://xapi.void888.top/api/admin/me", headers=headers2).status_code == 401


def test_oidc_refresh_token_rotation_and_manual_unbind(oidc_env) -> None:
    client, idp = oidc_env
    _, _, params = _start_login(client)
    idp.next_token_response = {
        "id_token": idp.make_id_token(sub="1", nonce=params["nonce"]),
        "access_token": "at-1",
        "refresh_token": "rt-v1",
        "expires_in": 3600,
    }
    client.get("/api/auth/oidc/callback", params={"code": "c1", "state": params["state"]}, follow_redirects=False)
    token = client.post("/api/auth/oidc/bind", json={"username": "admin", "password": "admin123"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 第一次 refresh 返回轮换后的新 refresh_token="rt-v2"
    idp.refresh_responses.append(
        (
            200,
            {
                "access_token": "at-2",
                "refresh_token": "rt-v2",
                "id_token": idp.make_id_token(sub="1", nonce=None),
                "expires_in": 3600,
            },
        )
    )
    idp.refresh_responses.append(
        (
            200,
            {
                "access_token": "at-3",
                "refresh_token": "rt-v3",
                "expires_in": 3600,
            },
        )
    )
    r1 = client.post("/api/auth/oidc/refresh", headers=headers)
    assert r1.status_code == 200
    assert idp.seen_token_forms[-1]["refresh_token"] == "rt-v1"

    # 第二次 refresh 必须使用保存下来的新 refresh_token="rt-v2"，而非旧的 rt-v1
    r2 = client.post("/api/auth/oidc/refresh", headers={"Authorization": f"Bearer {r1.json()['token']}"})
    assert r2.status_code == 200
    assert idp.seen_token_forms[-1]["refresh_token"] == "rt-v2"

    # 个人设置中手动解绑 OIDC，返回新本地令牌且不再处于绑定状态
    unbind = client.delete("/api/admin/me/oidc", headers={"Authorization": f"Bearer {r2.json()['token']}"})
    assert unbind.status_code == 200
    new_headers = {"Authorization": f"Bearer {unbind.json()['token']}"}
    status_after = client.get("/api/admin/me/oidc", headers=new_headers)
    assert status_after.status_code == 200
    assert status_after.json()["bound"] is False


def test_session_expire_hours_env_override(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("SESSION_EXPIRE_HOURS", "12")
    from app.config import reset_settings

    reset_settings()
    resp = client.post("/api/admin/login", json={"username": "admin", "password": "admin123"})
    assert resp.status_code == 200
    decoded = jwt.decode(resp.json()["token"], "unit-test-secret-key", algorithms=["HS256"])
    ttl_seconds = decoded["exp"] - int(datetime.now(UTC).timestamp())
    assert 11 * 3600 < ttl_seconds <= 12 * 3600 + 60
    reset_settings()
