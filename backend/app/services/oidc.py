"""统一身份中心 OIDC Core 1.0 + PKCE S256 + Back-Channel Logout 1.0 服务。

设计约束：
- SQLite 写事务绝不跨网络 I/O：所有 HTTP 调用（Discovery / JWKS / Token / UserInfo）
  均在数据库事务外完成，拿到结果后再用独立短事务落库。
- 严禁自动绑定：永远只按 ``(oidc_issuer, oidc_sub)`` 精确查找 ``user_oidc_bindings``，
  绝不按 email / preferred_username / name 匹配本地账号。
- 所有敏感令牌（id_token / refresh_token / access_token）使用 ``app_secret_key`` 加密落库，
  绝不下发到浏览器 localStorage 或 URL。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
import jwt
from fastapi import Request
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.config import Settings, get_settings
from app.crypto import decrypt_secret, encrypt_secret
from app.models import (
    Admin,
    OidcAuthState,
    OidcExchangeCode,
    OidcPendingBind,
    OidcSession,
    UserOidcBinding,
)

BACKCHANNEL_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
ALLOWED_OIDC_PROMPTS = frozenset({"none", "login", "consent", "select_account"})
SILENT_LOGIN_ERRORS = frozenset(
    {"login_required", "interaction_required", "consent_required", "account_selection_required"}
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})
OIDC_TX_COOKIE = "xapi_oidc_tx"
OIDC_BIND_COOKIE = "xapi_oidc_bind"
OIDC_EXCHANGE_COOKIE = "xapi_oidc_exchange"
_JWKS_FORCE_REFRESH_COOLDOWN_SECONDS = 10.0


class OidcError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(slots=True)
class _CacheEntry:
    value: Any
    expires_at: float


_discovery_cache: dict[str, _CacheEntry] = {}
_jwks_cache: dict[str, _CacheEntry] = {}
_jwks_force_refresh_at: dict[str, float] = {}


def reset_oidc_caches() -> None:
    _discovery_cache.clear()
    _jwks_cache.clear()
    _jwks_force_refresh_at.clear()


def normalize_issuer(issuer: str) -> str:
    return issuer.strip().rstrip("/")


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sanitize_next_path(raw: str | None) -> str:
    value = (raw or "").strip()
    if not value or not value.startswith("/"):
        return "/"
    if value.startswith("//") or value.startswith("/\\"):
        return "/"
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        return "/"
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return "/"
    if parsed.path in {"/login"} or parsed.path.startswith("/auth/oidc/"):
        return "/"
    return value


def _extract_origin(url_text: str | None) -> str | None:
    if not url_text:
        return None
    parsed = urlparse(url_text.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _request_scheme_and_host(request: Request) -> tuple[str, str]:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    scheme = forwarded_proto if forwarded_proto in {"http", "https"} else (request.url.scheme or "http").lower()
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",", 1)[0].strip()
    host = forwarded_host or (request.headers.get("host") or "").strip() or (request.url.netloc or "")
    return scheme, host.lower()


def resolve_redirect_uri(request: Request, settings: Settings | None = None) -> str:
    """按请求来源从允许列表中解析 OIDC 回调地址，兼容多域名与 nginx $host 剥离非标端口。"""
    cfg = settings or get_settings()
    allowed = cfg.oidc_allowed_redirect_uris
    scheme, host = _request_scheme_and_host(request)

    candidate_origins: list[str] = []
    if host:
        candidate_origins.append(f"{scheme}://{host}")
    for header_name in ("origin", "referer"):
        origin = _extract_origin(request.headers.get(header_name))
        if origin and origin not in candidate_origins:
            candidate_origins.append(origin)

    # 1. 精确 origin 匹配
    for origin in candidate_origins:
        for uri in allowed:
            if _extract_origin(uri) == origin:
                return uri

    # 2. 按 hostname 匹配（nginx 使用 proxy_set_header Host $host 时会丢掉 :344 端口）
    request_hostname = (urlparse(f"{scheme}://{host}").hostname or "").lower() if host else ""
    if request_hostname:
        for uri in allowed:
            if (urlparse(uri).hostname or "").lower() == request_hostname:
                return uri

    # 3. 本地开发 / 单元测试 loopback 放行
    if request_hostname in LOOPBACK_HOSTS and host:
        return f"{scheme}://{host}/api/auth/oidc/callback"

    if allowed:
        return allowed[0]
    base = cfg.app_base_url.rstrip("/")
    return f"{base}/api/auth/oidc/callback"


def resolve_public_origin(request: Request, settings: Settings | None = None) -> str:
    uri = resolve_redirect_uri(request, settings=settings)
    origin = _extract_origin(uri)
    if origin:
        return origin
    return (settings or get_settings()).app_base_url.rstrip("/")


def is_secure_cookie(request: Request, redirect_uri: str | None = None) -> bool:
    if redirect_uri and redirect_uri.lower().startswith("https://"):
        return True
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    if forwarded_proto == "https":
        return True
    return (request.url.scheme or "").lower() == "https"


def _default_discovery(issuer: str) -> dict[str, Any]:
    base = normalize_issuer(issuer)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth2/authorize",
        "token_endpoint": f"{base}/oauth2/token",
        "userinfo_endpoint": f"{base}/oauth2/userinfo",
        "end_session_endpoint": f"{base}/oauth2/logout",
        "jwks_uri": f"{base}/.well-known/jwks.json",
        "backchannel_logout_supported": True,
    }


async def get_discovery(settings: Settings | None = None, *, force_refresh: bool = False) -> dict[str, Any]:
    cfg = settings or get_settings()
    issuer = normalize_issuer(cfg.oidc_issuer)
    now = time.monotonic()
    cached = _discovery_cache.get(issuer)
    if not force_refresh and cached is not None and cached.expires_at > now:
        return cached.value

    url = f"{issuer}/.well-known/openid-configuration"
    try:
        async with httpx.AsyncClient(timeout=cfg.oidc_timeout_seconds) as client:
            response = await client.get(url, headers={"Accept": "application/json"})
            response.raise_for_status()
            payload = response.json()
    except Exception as error:
        if cached is not None:
            return cached.value
        raise OidcError("idp_unavailable", f"无法获取统一身份中心配置：{error}", status_code=502) from error

    if not isinstance(payload, dict):
        raise OidcError("idp_invalid_metadata", "统一身份中心元数据格式错误", status_code=502)

    merged = {**_default_discovery(issuer), **payload}
    if normalize_issuer(str(merged.get("issuer") or "")) != issuer:
        raise OidcError("idp_issuer_mismatch", "统一身份中心 Issuer 校验失败", status_code=502)

    _discovery_cache[issuer] = _CacheEntry(
        value=merged,
        expires_at=now + max(60, int(cfg.oidc_discovery_cache_ttl_seconds)),
    )
    return merged


async def get_jwks(settings: Settings | None = None, *, force_refresh: bool = False) -> jwt.PyJWKSet:
    cfg = settings or get_settings()
    issuer = normalize_issuer(cfg.oidc_issuer)
    now = time.monotonic()
    cached = _jwks_cache.get(issuer)
    if not force_refresh and cached is not None and cached.expires_at > now:
        return cached.value

    discovery = await get_discovery(cfg)
    jwks_uri = str(discovery.get("jwks_uri") or f"{issuer}/.well-known/jwks.json")
    try:
        async with httpx.AsyncClient(timeout=cfg.oidc_timeout_seconds) as client:
            response = await client.get(jwks_uri, headers={"Accept": "application/json"})
            response.raise_for_status()
            payload = response.json()
        key_set = jwt.PyJWKSet.from_dict(payload)
    except Exception as error:
        if cached is not None and not force_refresh:
            return cached.value
        raise OidcError("jwks_unavailable", f"无法获取统一身份中心公钥集：{error}", status_code=502) from error

    _jwks_cache[issuer] = _CacheEntry(
        value=key_set,
        expires_at=now + max(60, int(cfg.oidc_jwks_cache_ttl_seconds)),
    )
    return key_set


def _pick_jwk(key_set: jwt.PyJWKSet, kid: str | None) -> jwt.PyJWK | None:
    if kid:
        for key in key_set.keys:
            if key.key_id == kid:
                return key
        return None
    if len(key_set.keys) == 1:
        return key_set.keys[0]
    for key in key_set.keys:
        if getattr(key, "algorithm_name", None) in {None, "RS256"}:
            return key
    return None


async def _decode_rs256_jwt(
    token: str,
    *,
    settings: Settings | None = None,
    leeway: int = 30,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    issuer = normalize_issuer(cfg.oidc_issuer)
    client_id = cfg.oidc_client_id.strip()

    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as error:
        raise OidcError("invalid_token", "JWT 头部格式不合法") from error

    if header.get("alg") != "RS256":
        raise OidcError("invalid_alg", "仅接受 RS256 签名令牌")

    kid = header.get("kid")
    key_set = await get_jwks(cfg, force_refresh=False)
    jwk = _pick_jwk(key_set, kid if isinstance(kid, str) else None)

    async def _try_refresh() -> jwt.PyJWK | None:
        now = time.monotonic()
        last = _jwks_force_refresh_at.get(issuer, 0.0)
        if now - last < _JWKS_FORCE_REFRESH_COOLDOWN_SECONDS:
            return None
        _jwks_force_refresh_at[issuer] = now
        refreshed = await get_jwks(cfg, force_refresh=True)
        return _pick_jwk(refreshed, kid if isinstance(kid, str) else None)

    if jwk is None:
        jwk = await _try_refresh()
    if jwk is None:
        raise OidcError("unknown_kid", "未找到匹配的 JWKS 验签公钥")

    def _decode(signing_key: jwt.PyJWK) -> dict[str, Any]:
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=issuer,
            leeway=leeway,
            options={"require": ["exp", "iss", "aud"]},
        )

    try:
        claims = _decode(jwk)
    except jwt.InvalidSignatureError as error:
        refreshed_key = await _try_refresh()
        if refreshed_key is None:
            raise OidcError("invalid_signature", "令牌签名校验失败") from error
        try:
            claims = _decode(refreshed_key)
        except jwt.PyJWTError as retry_error:
            raise OidcError("invalid_token", f"令牌校验失败：{retry_error}") from retry_error
    except jwt.PyJWTError as error:
        raise OidcError("invalid_token", f"令牌校验失败：{error}") from error

    return claims


async def verify_id_token(
    id_token: str,
    *,
    expected_nonce: str | None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    claims = await _decode_rs256_jwt(id_token, settings=cfg)

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise OidcError("invalid_id_token", "ID Token 缺少 sub 声明")

    aud = claims.get("aud")
    if isinstance(aud, list) and len(aud) > 1:
        azp = claims.get("azp")
        if azp != cfg.oidc_client_id.strip():
            raise OidcError("invalid_azp", "ID Token azp 与客户端不匹配")

    if expected_nonce is not None:
        token_nonce = claims.get("nonce")
        if not isinstance(token_nonce, str) or not hmac.compare_digest(token_nonce, expected_nonce):
            raise OidcError("invalid_nonce", "ID Token nonce 校验失败")

    return claims


async def verify_logout_token(
    logout_token: str,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """按 OIDC Back-Channel Logout 1.0 严格校验 logout_token。"""
    cfg = settings or get_settings()
    claims = await _decode_rs256_jwt(logout_token, settings=cfg)

    # Back-Channel Logout 1.0 §2.4: logout_token 严禁包含 nonce（防止拿普通 id_token 冒充）
    if "nonce" in claims:
        raise OidcError("invalid_logout_token", "logout_token 不得包含 nonce 声明")

    if not isinstance(claims.get("iat"), int | float):
        raise OidcError("invalid_logout_token", "logout_token 缺少 iat 声明")

    events = claims.get("events")
    if not isinstance(events, dict) or not isinstance(events.get(BACKCHANNEL_LOGOUT_EVENT), dict):
        raise OidcError("invalid_logout_token", "logout_token 缺少标准 backchannel-logout events 声明")

    sub = claims.get("sub")
    sid = claims.get("sid")
    has_sub = isinstance(sub, str) and bool(sub.strip())
    has_sid = isinstance(sid, str) and bool(sid.strip())
    if not has_sub and not has_sid:
        raise OidcError("invalid_logout_token", "logout_token 必须包含 sub 或 sid")

    return claims


async def exchange_authorization_code(
    *,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    discovery = await get_discovery(cfg)
    token_endpoint = str(discovery["token_endpoint"])
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": cfg.oidc_client_id.strip(),
        "client_secret": cfg.oidc_client_secret.strip(),
        "code_verifier": code_verifier,
    }
    try:
        async with httpx.AsyncClient(timeout=cfg.oidc_timeout_seconds) as client:
            response = await client.post(
                token_endpoint,
                data=form,
                headers={"Accept": "application/json"},
            )
    except Exception as error:
        raise OidcError("token_exchange_failed", f"令牌端点请求失败：{error}", status_code=502) from error

    if response.status_code >= 400:
        detail = ""
        try:
            body = response.json()
            detail = str(body.get("error_description") or body.get("error") or "")
        except Exception:
            detail = response.text[:200]
        raise OidcError("token_exchange_failed", f"授权码换取令牌失败：{detail or response.status_code}")

    try:
        payload = response.json()
    except Exception as error:
        raise OidcError("token_exchange_failed", "令牌端点返回了无效 JSON", status_code=502) from error
    if not isinstance(payload, dict) or not payload.get("id_token"):
        raise OidcError("token_exchange_failed", "令牌响应缺少 id_token", status_code=502)
    return payload


async def fetch_userinfo(access_token: str, settings: Settings | None = None) -> dict[str, Any]:
    cfg = settings or get_settings()
    discovery = await get_discovery(cfg)
    userinfo_endpoint = str(discovery["userinfo_endpoint"])
    async with httpx.AsyncClient(timeout=cfg.oidc_timeout_seconds) as client:
        response = await client.get(
            userinfo_endpoint,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
        )
    if response.status_code == 401:
        raise OidcError("userinfo_unauthorized", "统一身份中心会话已失效", status_code=401)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise OidcError("userinfo_invalid", "用户信息端点返回了无效格式", status_code=502)
    return payload


def extract_identity_claims(id_claims: dict[str, Any], userinfo: dict[str, Any] | None = None) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if userinfo:
        merged.update(userinfo)
    merged.update(id_claims)

    def _opt_str(key: str) -> str | None:
        val = merged.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        return None

    groups_raw = merged.get("groups")
    groups = [str(item).strip() for item in groups_raw if isinstance(item, str) and item.strip()] if isinstance(groups_raw, list) else []
    role = _opt_str("role") or (groups[0] if groups else None)
    return {
        "sub": str(id_claims["sub"]).strip(),
        "sid": _opt_str("sid"),
        "username": _opt_str("preferred_username"),
        "name": _opt_str("name") or _opt_str("nickname") or _opt_str("preferred_username"),
        "email": _opt_str("email"),
        "role": role,
        "groups": groups,
    }


def normalize_prompt(raw: str | None) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None
    tokens = value.split()
    if any(token not in ALLOWED_OIDC_PROMPTS for token in tokens):
        raise OidcError("invalid_request", "不支持的 prompt 参数")
    if "none" in tokens and len(tokens) > 1:
        raise OidcError("invalid_request", "prompt=none 不能与其他 prompt 值混用")
    return " ".join(tokens)


async def build_authorize_redirect(
    db: Session,
    *,
    request: Request,
    next_path: str | None = None,
    prompt: str | None = None,
    settings: Settings | None = None,
) -> tuple[str, str, bool]:
    """创建防 CSRF/PKCE 状态并生成 IdP 授权重定向地址。返回 (authorize_url, tx_token, secure_cookie)。"""
    cfg = settings or get_settings()
    if not cfg.oidc_configured:
        raise OidcError("oidc_not_configured", "尚未配置 OIDC 客户端密钥", status_code=503)

    normalized_prompt = normalize_prompt(prompt)

    # 先拉取 Discovery（网络 I/O 在写事务外）
    discovery = await get_discovery(cfg)
    authorize_endpoint = str(discovery["authorization_endpoint"])

    redirect_uri = resolve_redirect_uri(request, settings=cfg)
    safe_next = sanitize_next_path(next_path)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    tx_token = secrets.token_urlsafe(32)
    code_verifier, code_challenge = pkce_pair()
    now = utcnow()

    cleanup_expired_oidc_records(db)
    db.add(
        OidcAuthState(
            state=state,
            tx_token_hash=hash_token(tx_token),
            nonce=nonce,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
            next_path=safe_next,
            expires_at=now + timedelta(seconds=max(60, int(cfg.oidc_state_ttl_seconds))),
            created_at=now,
        )
    )
    db.commit()

    query_params: dict[str, str] = {
        "response_type": "code",
        "client_id": cfg.oidc_client_id.strip(),
        "redirect_uri": redirect_uri,
        "scope": cfg.oidc_scope.strip() or "openid profile email",
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if normalized_prompt:
        query_params["prompt"] = normalized_prompt
    query = urlencode(query_params)
    return f"{authorize_endpoint}?{query}", tx_token, is_secure_cookie(request, redirect_uri)


def create_oidc_session(
    db: Session,
    *,
    admin_id: int,
    oidc_issuer: str,
    oidc_sub: str,
    oidc_sid: str | None,
    id_token: str,
    refresh_token: str | None = None,
    access_token: str | None = None,
    token_expires_at: datetime | None = None,
    settings: Settings | None = None,
) -> OidcSession:
    cfg = settings or get_settings()
    now = utcnow()
    session = OidcSession(
        id=secrets.token_urlsafe(32),
        local_user_id=admin_id,
        oidc_issuer=normalize_issuer(oidc_issuer),
        oidc_sub=oidc_sub,
        oidc_sid=oidc_sid,
        id_token_encrypted=encrypt_secret(id_token, cfg.app_secret_key),
        refresh_token_encrypted=(
            encrypt_secret(refresh_token, cfg.app_secret_key) if refresh_token else None
        ),
        access_token_encrypted=(
            encrypt_secret(access_token, cfg.app_secret_key) if access_token else None
        ),
        token_expires_at=token_expires_at,
        expires_at=now + timedelta(hours=int(cfg.session_expire_hours)),
        revoked_at=None,
        created_at=now,
        updated_at=now,
    )
    db.add(session)
    return session


def create_pending_bind(
    db: Session,
    *,
    oidc_issuer: str,
    identity: dict[str, Any],
    id_token: str,
    refresh_token: str | None,
    access_token: str | None,
    token_expires_at: datetime | None,
    next_path: str,
    settings: Settings | None = None,
) -> OidcPendingBind:
    cfg = settings or get_settings()
    now = utcnow()
    record = OidcPendingBind(
        id=secrets.token_urlsafe(32),
        oidc_issuer=normalize_issuer(oidc_issuer),
        oidc_sub=str(identity["sub"]),
        oidc_sid=identity.get("sid"),
        oidc_username=identity.get("username"),
        oidc_name=identity.get("name"),
        oidc_email=identity.get("email"),
        oidc_role=identity.get("role"),
        oidc_groups_json=json.dumps(identity.get("groups") or [], ensure_ascii=False),
        id_token_encrypted=encrypt_secret(id_token, cfg.app_secret_key),
        refresh_token_encrypted=(
            encrypt_secret(refresh_token, cfg.app_secret_key) if refresh_token else None
        ),
        access_token_encrypted=(
            encrypt_secret(access_token, cfg.app_secret_key) if access_token else None
        ),
        token_expires_at=token_expires_at,
        next_path=sanitize_next_path(next_path),
        expires_at=now + timedelta(seconds=max(60, int(cfg.oidc_pending_ttl_seconds))),
        consumed_at=None,
        created_at=now,
    )
    db.add(record)
    return record


def create_exchange_code(
    db: Session,
    *,
    admin_id: int,
    oidc_session_id: str,
    next_path: str,
    settings: Settings | None = None,
) -> OidcExchangeCode:
    cfg = settings or get_settings()
    now = utcnow()
    code = OidcExchangeCode(
        id=secrets.token_urlsafe(32),
        local_user_id=admin_id,
        oidc_session_id=oidc_session_id,
        next_path=sanitize_next_path(next_path),
        expires_at=now + timedelta(seconds=max(30, int(cfg.oidc_exchange_ttl_seconds))),
        consumed_at=None,
        created_at=now,
    )
    db.add(code)
    return code


def revoke_user_oidc_sessions(db: Session, local_user_id: int) -> int:
    now = utcnow()
    rows = db.scalars(
        select(OidcSession).where(
            OidcSession.local_user_id == local_user_id,
            OidcSession.revoked_at.is_(None),
        )
    ).all()
    for row in rows:
        row.revoked_at = now
        row.updated_at = now
    return len(rows)


def apply_backchannel_logout(
    db: Session,
    *,
    oidc_issuer: str,
    oidc_sub: str | None,
    oidc_sid: str | None,
) -> list[str]:
    """根据 logout_token 中的 sub / sid 立即使本地全部对应会话失效，返回受影响的本地用户名列表。"""
    issuer = normalize_issuer(oidc_issuer)
    now = utcnow()
    affected_admin_ids: set[int] = set()

    if oidc_sub:
        binding = db.scalar(
            select(UserOidcBinding).where(
                UserOidcBinding.oidc_issuer == issuer,
                UserOidcBinding.oidc_sub == oidc_sub,
            )
        )
        if binding is not None:
            affected_admin_ids.add(binding.local_user_id)
        # 清理该 sub 的未完成绑定票据，防止登出后继续完成绑定
        db.execute(
            delete(OidcPendingBind).where(
                OidcPendingBind.oidc_issuer == issuer,
                OidcPendingBind.oidc_sub == oidc_sub,
            )
        )

    if oidc_sid:
        sid_sessions = db.scalars(
            select(OidcSession).where(
                OidcSession.oidc_issuer == issuer,
                OidcSession.oidc_sid == oidc_sid,
                OidcSession.revoked_at.is_(None),
            )
        ).all()
        for session in sid_sessions:
            session.revoked_at = now
            session.updated_at = now
            affected_admin_ids.add(session.local_user_id)

    usernames: list[str] = []
    for admin_id in affected_admin_ids:
        revoke_user_oidc_sessions(db, admin_id)
        admin = db.get(Admin, admin_id)
        if admin is not None:
            admin.token_version = int(admin.token_version or 0) + 1
            usernames.append(admin.username)

    return usernames


async def build_idp_logout_url(
    *,
    id_token_hint: str | None,
    post_logout_redirect_uri: str,
    settings: Settings | None = None,
) -> str:
    cfg = settings or get_settings()
    try:
        discovery = await get_discovery(cfg)
        end_session_endpoint = str(discovery.get("end_session_endpoint") or f"{normalize_issuer(cfg.oidc_issuer)}/oauth2/logout")
    except OidcError:
        end_session_endpoint = f"{normalize_issuer(cfg.oidc_issuer)}/oauth2/logout"

    params: dict[str, str] = {"post_logout_redirect_uri": post_logout_redirect_uri}
    if id_token_hint:
        params["id_token_hint"] = id_token_hint
    else:
        params["client_id"] = cfg.oidc_client_id.strip()
    return f"{end_session_endpoint}?{urlencode(params)}"


async def refresh_oidc_session(
    db: Session,
    session_id: str,
    *,
    settings: Settings | None = None,
) -> OidcSession:
    """使用 refresh_token 换新令牌，并严格保存轮换后的新 refresh_token。"""
    cfg = settings or get_settings()
    record = db.get(OidcSession, session_id)
    now = utcnow()
    if record is None or record.revoked_at is not None or record.expires_at <= now:
        raise OidcError("session_revoked", "OIDC 会话已失效", status_code=401)
    if not record.refresh_token_encrypted:
        raise OidcError("no_refresh_token", "当前会话没有 refresh_token", status_code=400)

    refresh_token = decrypt_secret(record.refresh_token_encrypted, cfg.app_secret_key)
    expected_sub = record.oidc_sub
    local_user_id = record.local_user_id
    # 网络 I/O 前结束当前读事务，避免 SQLite 持锁
    db.rollback()

    discovery = await get_discovery(cfg)
    token_endpoint = str(discovery["token_endpoint"])
    try:
        async with httpx.AsyncClient(timeout=cfg.oidc_timeout_seconds) as client:
            response = await client.post(
                token_endpoint,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": cfg.oidc_client_id.strip(),
                    "client_secret": cfg.oidc_client_secret.strip(),
                },
                headers={"Accept": "application/json"},
            )
    except Exception as error:
        raise OidcError("refresh_failed", f"刷新令牌请求失败：{error}", status_code=502) from error

    if response.status_code in {400, 401}:
        # IdP 返回 invalid_grant 等错误说明会话已被吊销，立即作废本地会话
        fresh = db.get(OidcSession, session_id)
        if fresh is not None:
            fresh.revoked_at = utcnow()
            fresh.updated_at = utcnow()
        admin = db.get(Admin, local_user_id)
        if admin is not None:
            admin.token_version = int(admin.token_version or 0) + 1
        db.commit()
        raise OidcError("session_revoked", "统一身份中心会话已失效，请重新登录", status_code=401)

    if response.status_code >= 400:
        raise OidcError("refresh_failed", f"刷新令牌失败 ({response.status_code})", status_code=502)

    payload = response.json()
    new_id_token = payload.get("id_token")
    if isinstance(new_id_token, str) and new_id_token:
        claims = await verify_id_token(new_id_token, expected_nonce=None, settings=cfg)
        if claims.get("sub") != expected_sub:
            raise OidcError("sub_mismatch", "刷新后的 ID Token 身份不匹配", status_code=401)

    fresh = db.get(OidcSession, session_id)
    if fresh is None or fresh.revoked_at is not None:
        raise OidcError("session_revoked", "OIDC 会话已失效", status_code=401)

    updated_now = utcnow()
    if isinstance(new_id_token, str) and new_id_token:
        fresh.id_token_encrypted = encrypt_secret(new_id_token, cfg.app_secret_key)
    new_refresh = payload.get("refresh_token")
    if isinstance(new_refresh, str) and new_refresh:
        # 必须覆盖保存轮换后的新 refresh_token，旧令牌已作废
        fresh.refresh_token_encrypted = encrypt_secret(new_refresh, cfg.app_secret_key)
    new_access = payload.get("access_token")
    if isinstance(new_access, str) and new_access:
        fresh.access_token_encrypted = encrypt_secret(new_access, cfg.app_secret_key)
    expires_in = payload.get("expires_in")
    if isinstance(expires_in, int | float) and expires_in > 0:
        fresh.token_expires_at = updated_now + timedelta(seconds=int(expires_in))
    fresh.updated_at = updated_now
    db.commit()
    db.refresh(fresh)
    return fresh


def cleanup_expired_oidc_records(db: Session) -> int:
    now = utcnow()
    removed = 0
    for model in (OidcAuthState, OidcPendingBind, OidcExchangeCode):
        result = db.execute(delete(model).where(model.expires_at < now))
        removed += result.rowcount or 0
    session_cutoff = now - timedelta(days=1)
    result = db.execute(delete(OidcSession).where(OidcSession.expires_at < session_cutoff))
    removed += result.rowcount or 0
    return removed
