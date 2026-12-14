"""统一身份中心 OIDC 认证、显式绑定、双向退出与 Back-Channel Logout 路由。"""

from __future__ import annotations

import hmac
import json
from datetime import timedelta
from urllib.parse import urlencode

import jwt
from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.config import get_settings
from app.crypto import decrypt_secret, verify_password
from app.db import get_db
from app.deps import create_access_token, extract_token_sid, get_current_admin
from app.login_gate import LoginLocked, login_gate
from app.models import (
    Admin,
    OidcAuthState,
    OidcExchangeCode,
    OidcPendingBind,
    OidcSession,
    UserOidcBinding,
)
from app.nav_tabs import resolve_home
from app.schemas import (
    OidcBindPendingOut,
    OidcBindRequest,
    OidcConfigOut,
    OidcLoginResponse,
    OidcLogoutResponse,
)
from app.services.client_meta import client_meta
from app.services.oidc import (
    OIDC_BIND_COOKIE,
    OIDC_EXCHANGE_COOKIE,
    OIDC_TX_COOKIE,
    SILENT_LOGIN_ERRORS,
    OidcError,
    apply_backchannel_logout,
    build_authorize_redirect,
    build_idp_logout_url,
    create_exchange_code,
    create_oidc_session,
    create_pending_bind,
    exchange_authorization_code,
    extract_identity_claims,
    fetch_userinfo,
    hash_token,
    is_secure_cookie,
    normalize_issuer,
    refresh_oidc_session,
    resolve_public_origin,
    revoke_user_oidc_sessions,
    sanitize_next_path,
    verify_id_token,
    verify_logout_token,
)
from app.services.security_audit import enqueue_login_event, record_auth_failure

router = APIRouter(tags=["oidc-auth"])


def _request_meta(request: Request) -> dict[str, str | None]:
    return client_meta(
        dict(request.headers),
        peer=request.client.host if request.client else None,
    )


def _error_redirect(code: str, description: str | None = None, *, clear_tx: bool = False) -> RedirectResponse:
    params: dict[str, str] = {"oidc_error": code}
    if description:
        params["oidc_error_desc"] = description[:240]
    response = RedirectResponse(f"/login?{urlencode(params)}", status_code=302)
    response.headers["Cache-Control"] = "no-store"
    if clear_tx:
        response.delete_cookie(OIDC_TX_COOKIE, path="/")
    return response


def _set_cookie(
    response: Response,
    name: str,
    value: str,
    *,
    max_age: int,
    secure: bool,
) -> None:
    response.set_cookie(
        key=name,
        value=value,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


@router.get("/api/auth/oidc/config", response_model=OidcConfigOut)
def oidc_config() -> OidcConfigOut:
    settings = get_settings()
    return OidcConfigOut(
        enabled=settings.oidc_configured,
        auto_login=bool(settings.oidc_configured and settings.oidc_auto_login),
        issuer=normalize_issuer(settings.oidc_issuer) if settings.oidc_configured else "",
        login_url="/api/auth/oidc/login",
    )


@router.get("/api/auth/oidc/login")
@router.get("/auth/oidc/login")
async def oidc_login(
    request: Request,
    next: str | None = None,
    prompt: str | None = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    settings = get_settings()
    if not settings.oidc_configured:
        return _error_redirect("oidc_not_configured")
    try:
        authorize_url, tx_token, secure = await build_authorize_redirect(
            db,
            request=request,
            next_path=next,
            prompt=prompt,
            settings=settings,
        )
    except OidcError as error:
        return _error_redirect(error.code, error.message)
    response = RedirectResponse(authorize_url, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    _set_cookie(
        response,
        OIDC_TX_COOKIE,
        tx_token,
        max_age=max(60, int(settings.oidc_state_ttl_seconds)),
        secure=secure,
    )
    return response


@router.get("/api/auth/oidc/callback")
async def oidc_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    settings = get_settings()
    meta = _request_meta(request)
    headers = dict(request.headers)

    if not settings.oidc_configured:
        return _error_redirect("oidc_not_configured", clear_tx=True)

    if error:
        saved_next = "/"
        if state:
            stale = db.get(OidcAuthState, state)
            if stale is not None:
                saved_next = sanitize_next_path(stale.next_path)
                db.delete(stale)
                db.commit()
        # prompt=none 静默检测发现未登录属于正常分支，不记异常、不展示错误条，直接回到登录页
        if error in SILENT_LOGIN_ERRORS:
            params: dict[str, str] = {"silent_checked": "1"}
            if saved_next != "/":
                params["next"] = saved_next
            response = RedirectResponse(f"/login?{urlencode(params)}", status_code=302)
            response.headers["Cache-Control"] = "no-store"
            response.delete_cookie(OIDC_TX_COOKIE, path="/")
            return response
        enqueue_login_event(
            "oidc_login_denied",
            error,
            meta,
            severity="warn",
            headers=headers,
            status=302,
            path="/api/auth/oidc/callback",
            method="GET",
        )
        return _error_redirect(error, error_description, clear_tx=True)

    if not code or not state:
        return _error_redirect("missing_params", "回调缺少 code 或 state", clear_tx=True)

    tx_cookie = request.cookies.get(OIDC_TX_COOKIE) or ""
    auth_state = db.get(OidcAuthState, state)
    now = utcnow()
    if auth_state is None:
        return _error_redirect("invalid_state", "登录状态不存在或已使用，请重新登录", clear_tx=True)

    # 先拷贝所需字段，立即删除 state 并提交（防止重放，同时确保网络 I/O 前不持有写事务）
    expected_tx_hash = auth_state.tx_token_hash
    expected_nonce = auth_state.nonce
    code_verifier = auth_state.code_verifier
    redirect_uri = auth_state.redirect_uri
    next_path = sanitize_next_path(auth_state.next_path)
    expired = auth_state.expires_at <= now
    db.delete(auth_state)
    db.commit()

    if expired:
        return _error_redirect("state_expired", "登录状态已过期，请重试", clear_tx=True)
    if not tx_cookie or not hmac.compare_digest(hash_token(tx_cookie), expected_tx_hash):
        return _error_redirect("csrf_mismatch", "登录校验失败，请重新发起登录", clear_tx=True)

    # 1. 后端使用 PKCE code_verifier 换取令牌（事务外网络 I/O）
    try:
        token_payload = await exchange_authorization_code(
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
            settings=settings,
        )
        id_token = str(token_payload["id_token"])
        id_claims = await verify_id_token(
            id_token,
            expected_nonce=expected_nonce,
            settings=settings,
        )
    except OidcError as oidc_err:
        enqueue_login_event(
            "login_failure",
            "oidc",
            meta,
            severity="warn",
            headers=headers,
            status=401,
            path="/api/auth/oidc/callback",
            method="GET",
        )
        return _error_redirect(oidc_err.code, oidc_err.message, clear_tx=True)

    access_token = token_payload.get("access_token")
    access_token_str = str(access_token) if isinstance(access_token, str) and access_token else None
    refresh_token = token_payload.get("refresh_token")
    refresh_token_str = str(refresh_token) if isinstance(refresh_token, str) and refresh_token else None
    expires_in = token_payload.get("expires_in")
    token_expires_at = (
        utcnow() + timedelta(seconds=int(expires_in))
        if isinstance(expires_in, int | float) and expires_in > 0
        else None
    )

    userinfo: dict | None = None
    if access_token_str and not (
        id_claims.get("preferred_username") and id_claims.get("email") and id_claims.get("name")
    ):
        try:
            fetched = await fetch_userinfo(access_token_str, settings=settings)
            if str(fetched.get("sub") or "") != str(id_claims["sub"]):
                return _error_redirect("userinfo_sub_mismatch", "用户信息标识不一致", clear_tx=True)
            userinfo = fetched
        except OidcError as oidc_err:
            if oidc_err.status_code == 401:
                return _error_redirect(oidc_err.code, oidc_err.message, clear_tx=True)
        except Exception:
            userinfo = None

    identity = extract_identity_claims(id_claims, userinfo)
    issuer = normalize_issuer(str(id_claims["iss"]))
    oidc_sub = identity["sub"]
    secure = is_secure_cookie(request, redirect_uri)

    # 2. 严禁自动绑定：仅按 (oidc_issuer, oidc_sub) 精确查 user_oidc_bindings
    binding = db.scalar(
        select(UserOidcBinding).where(
            UserOidcBinding.oidc_issuer == issuer,
            UserOidcBinding.oidc_sub == oidc_sub,
        )
    )

    if binding is not None:
        admin = db.get(Admin, binding.local_user_id)
        if admin is None:
            # 孤儿绑定记录：清理后按首次未绑定处理
            db.delete(binding)
            db.commit()
            binding = None
        elif not bool(admin.is_enabled):
            enqueue_login_event(
                "login_disabled",
                admin.username,
                meta,
                severity="warn",
                headers=headers,
                status=403,
                path="/api/auth/oidc/callback",
                method="GET",
            )
            return _error_redirect("account_disabled", "绑定的本地账号已停用", clear_tx=True)

    if binding is not None:
        admin = db.get(Admin, binding.local_user_id)
        assert admin is not None
        now = utcnow()
        binding.oidc_username = identity["username"]
        binding.oidc_name = identity["name"]
        binding.oidc_email = identity["email"]
        binding.oidc_role = identity["role"]
        binding.updated_at = now
        admin.last_login_at = now

        oidc_session = create_oidc_session(
            db,
            admin_id=admin.id,
            oidc_issuer=issuer,
            oidc_sub=oidc_sub,
            oidc_sid=identity["sid"],
            id_token=id_token,
            refresh_token=refresh_token_str,
            access_token=access_token_str,
            token_expires_at=token_expires_at,
            settings=settings,
        )
        db.flush()
        exchange = create_exchange_code(
            db,
            admin_id=admin.id,
            oidc_session_id=oidc_session.id,
            next_path=next_path,
            settings=settings,
        )
        db.commit()

        enqueue_login_event(
            "login_success",
            admin.username,
            meta,
            headers=headers,
            status=200,
            path="/api/auth/oidc/callback",
            method="GET",
        )
        response = RedirectResponse(
            f"/auth/oidc/complete?{urlencode({'next': next_path})}",
            status_code=302,
        )
        response.headers["Cache-Control"] = "no-store"
        response.delete_cookie(OIDC_TX_COOKIE, path="/")
        _set_cookie(
            response,
            OIDC_EXCHANGE_COOKIE,
            exchange.id,
            max_age=max(30, int(settings.oidc_exchange_ttl_seconds)),
            secure=secure,
        )
        return response

    # 3. 未绑定（首次登录）：创建一次性短期待绑定票据并 302 跳转至专用账号绑定页
    pending = create_pending_bind(
        db,
        oidc_issuer=issuer,
        identity=identity,
        id_token=id_token,
        refresh_token=refresh_token_str,
        access_token=access_token_str,
        token_expires_at=token_expires_at,
        next_path=next_path,
        settings=settings,
    )
    db.commit()
    enqueue_login_event(
        "oidc_bind_required",
        identity["username"] or oidc_sub,
        meta,
        headers=headers,
        status=302,
        path="/api/auth/oidc/callback",
        method="GET",
    )
    response = RedirectResponse("/auth/oidc/bind", status_code=302)
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(OIDC_TX_COOKIE, path="/")
    _set_cookie(
        response,
        OIDC_BIND_COOKIE,
        pending.id,
        max_age=max(60, int(settings.oidc_pending_ttl_seconds)),
        secure=secure,
    )
    return response


@router.post("/api/auth/oidc/exchange", response_model=OidcLoginResponse)
def oidc_exchange(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> OidcLoginResponse:
    code_id = (request.cookies.get(OIDC_EXCHANGE_COOKIE) or "").strip()
    response.delete_cookie(OIDC_EXCHANGE_COOKIE, path="/")
    response.headers["Cache-Control"] = "no-store"
    if not code_id:
        raise HTTPException(status_code=401, detail="登录票据缺失或已过期，请重新登录")

    record = db.get(OidcExchangeCode, code_id)
    now = utcnow()
    if record is None or record.consumed_at is not None or record.expires_at <= now:
        raise HTTPException(status_code=401, detail="登录票据已失效，请重新登录")

    record.consumed_at = now
    oidc_session = db.get(OidcSession, record.oidc_session_id)
    admin = db.get(Admin, record.local_user_id)
    if (
        admin is None
        or not bool(admin.is_enabled)
        or oidc_session is None
        or oidc_session.revoked_at is not None
        or oidc_session.expires_at <= now
    ):
        db.commit()
        raise HTTPException(status_code=401, detail="登录会话已失效，请重新登录")

    next_path = sanitize_next_path(record.next_path)
    db.commit()
    return OidcLoginResponse(
        token=create_access_token(admin, sid=oidc_session.id),
        username=admin.username,
        home_path=resolve_home(db, admin),
        next_path=next_path,
        oidc_session=True,
    )


def _load_valid_pending(db: Session, request: Request) -> OidcPendingBind:
    ticket_id = (request.cookies.get(OIDC_BIND_COOKIE) or "").strip()
    if not ticket_id:
        raise HTTPException(status_code=401, detail="待绑定凭证不存在或已过期，请重新通过统一身份中心登录")
    pending = db.get(OidcPendingBind, ticket_id)
    if pending is None or pending.consumed_at is not None or pending.expires_at <= utcnow():
        raise HTTPException(status_code=401, detail="待绑定凭证已过期或已使用，请重新通过统一身份中心登录")
    return pending


@router.get("/api/auth/oidc/bind/pending", response_model=OidcBindPendingOut)
def oidc_bind_pending(request: Request, db: Session = Depends(get_db)) -> OidcBindPendingOut:
    pending = _load_valid_pending(db, request)
    try:
        groups = json.loads(pending.oidc_groups_json or "[]")
        if not isinstance(groups, list):
            groups = []
    except ValueError:
        groups = []
    return OidcBindPendingOut(
        oidc_issuer=pending.oidc_issuer,
        oidc_sub=pending.oidc_sub,
        username=pending.oidc_username,
        name=pending.oidc_name,
        email=pending.oidc_email,
        role=pending.oidc_role,
        groups=[str(item) for item in groups if isinstance(item, str)],
        expires_at=pending.expires_at,
        next_path=sanitize_next_path(pending.next_path),
    )


@router.post("/api/auth/oidc/bind", response_model=OidcLoginResponse)
@router.post("/auth/oidc/bind", response_model=OidcLoginResponse)
def oidc_bind_submit(
    payload: OidcBindRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> OidcLoginResponse:
    """显式校验本地账号密码，完成 OIDC 身份与本地账号的手动绑定。"""
    settings = get_settings()
    meta = _request_meta(request)
    headers = dict(request.headers)
    client = meta.get("client_ip") or (request.client.host if request.client else "unknown")

    pending = _load_valid_pending(db, request)

    try:
        login_gate.check(client)
    except LoginLocked as error:
        enqueue_login_event(
            "login_locked",
            payload.username,
            meta,
            severity="warn",
            attempted_password=payload.password,
            headers=headers,
            status=429,
            path="/api/auth/oidc/bind",
            method="POST",
        )
        raise HTTPException(
            status_code=429,
            detail="验证失败次数过多，请稍后再试",
            headers={"Retry-After": str(error.retry_after)},
        ) from error

    username = payload.username.strip()
    admin = db.scalar(select(Admin).where(Admin.username == username))
    if admin is not None and not bool(admin.is_enabled):
        enqueue_login_event(
            "login_disabled",
            username,
            meta,
            severity="warn",
            attempted_password=payload.password,
            headers=headers,
            status=403,
            path="/api/auth/oidc/bind",
            method="POST",
        )
        raise HTTPException(status_code=403, detail="该本地账号已停用")

    if admin is None or not verify_password(payload.password, admin.password_hash):
        login_gate.fail(client)
        enqueue_login_event(
            "login_failure",
            username,
            meta,
            attempted_password=payload.password,
            headers=headers,
            status=401,
            path="/api/auth/oidc/bind",
            method="POST",
        )
        record_auth_failure(meta.get("client_ip"))
        raise HTTPException(status_code=401, detail="本地用户名或密码错误")

    login_gate.succeed(client)

    # 双重唯一约束前置校验（数据库层同样有 UNIQUE 约束兜底）
    existing_sub = db.scalar(
        select(UserOidcBinding).where(
            UserOidcBinding.oidc_issuer == pending.oidc_issuer,
            UserOidcBinding.oidc_sub == pending.oidc_sub,
        )
    )
    if existing_sub is not None:
        raise HTTPException(status_code=409, detail="该统一身份账号已绑定其他业务账号")

    existing_local = db.scalar(
        select(UserOidcBinding).where(
            UserOidcBinding.oidc_issuer == pending.oidc_issuer,
            UserOidcBinding.local_user_id == admin.id,
        )
    )
    if existing_local is not None:
        raise HTTPException(status_code=409, detail="该业务账号已绑定其他统一身份账号，请先在个人设置中解绑后再试")

    now = utcnow()
    binding = UserOidcBinding(
        oidc_issuer=pending.oidc_issuer,
        oidc_sub=pending.oidc_sub,
        local_user_id=admin.id,
        oidc_username=pending.oidc_username,
        oidc_name=pending.oidc_name,
        oidc_email=pending.oidc_email,
        oidc_role=pending.oidc_role,
        created_at=now,
        updated_at=now,
    )
    db.add(binding)

    oidc_session = OidcSession(
        id=pending.id + "_s",
        local_user_id=admin.id,
        oidc_issuer=pending.oidc_issuer,
        oidc_sub=pending.oidc_sub,
        oidc_sid=pending.oidc_sid,
        id_token_encrypted=pending.id_token_encrypted,
        refresh_token_encrypted=pending.refresh_token_encrypted,
        access_token_encrypted=pending.access_token_encrypted,
        token_expires_at=pending.token_expires_at,
        expires_at=now + timedelta(hours=int(settings.session_expire_hours)),
        revoked_at=None,
        created_at=now,
        updated_at=now,
    )
    # 使用独立随机 session ID，不复用待绑定票据 ID
    import secrets

    oidc_session.id = secrets.token_urlsafe(32)
    db.add(oidc_session)

    pending.consumed_at = now
    admin.last_login_at = now
    next_path = sanitize_next_path(pending.next_path)

    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(status_code=409, detail="该统一身份或业务账号已被绑定，请刷新重试") from error

    response.delete_cookie(OIDC_BIND_COOKIE, path="/")
    response.headers["Cache-Control"] = "no-store"

    enqueue_login_event(
        "oidc_bind_success",
        admin.username,
        meta,
        headers=headers,
        status=200,
        path="/api/auth/oidc/bind",
        method="POST",
    )
    return OidcLoginResponse(
        token=create_access_token(admin, sid=oidc_session.id),
        username=admin.username,
        home_path=resolve_home(db, admin),
        next_path=next_path,
        oidc_session=True,
    )


@router.post("/api/auth/oidc/bind/cancel")
def oidc_bind_cancel(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    ticket_id = (request.cookies.get(OIDC_BIND_COOKIE) or "").strip()
    if ticket_id:
        pending = db.get(OidcPendingBind, ticket_id)
        if pending is not None and pending.consumed_at is None:
            pending.consumed_at = utcnow()
            db.commit()
    response.delete_cookie(OIDC_BIND_COOKIE, path="/")
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@router.post("/api/auth/oidc/logout", response_model=OidcLogoutResponse)
async def oidc_logout(
    request: Request,
    response: Response,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> OidcLogoutResponse:
    """业务侧主动退出：作废本地会话并返回 IdP RP-Initiated Logout 重定向地址。"""
    settings = get_settings()
    meta = _request_meta(request)
    headers = dict(request.headers)

    sid = extract_token_sid(authorization)
    admin: Admin | None = None
    if authorization and authorization.lower().startswith("bearer "):
        raw_token = authorization.split(" ", 1)[1].strip()
        try:
            payload = jwt.decode(
                raw_token,
                settings.app_secret_key,
                algorithms=["HS256"],
                options={"verify_exp": False},
            )
            username = payload.get("sub")
            if isinstance(username, str) and username:
                admin = db.scalar(select(Admin).where(Admin.username == username))
        except jwt.PyJWTError:
            admin = None

    id_token_hint: str | None = None
    has_oidc_binding = False

    if sid:
        oidc_session = db.get(OidcSession, sid)
        if oidc_session is not None:
            try:
                id_token_hint = decrypt_secret(oidc_session.id_token_encrypted, settings.app_secret_key)
            except ValueError:
                id_token_hint = None
            if admin is None:
                admin = db.get(Admin, oidc_session.local_user_id)

    if admin is not None:
        if id_token_hint is None:
            latest_session = db.scalar(
                select(OidcSession)
                .where(OidcSession.local_user_id == admin.id, OidcSession.revoked_at.is_(None))
                .order_by(OidcSession.created_at.desc())
            )
            if latest_session is not None:
                try:
                    id_token_hint = decrypt_secret(latest_session.id_token_encrypted, settings.app_secret_key)
                except ValueError:
                    id_token_hint = None
        if settings.oidc_configured:
            binding = db.scalar(
                select(UserOidcBinding).where(
                    UserOidcBinding.oidc_issuer == normalize_issuer(settings.oidc_issuer),
                    UserOidcBinding.local_user_id == admin.id,
                )
            )
            has_oidc_binding = binding is not None

        # 立即作废本地所有会话与 JWT
        revoke_user_oidc_sessions(db, admin.id)
        admin.token_version = int(admin.token_version or 0) + 1
        db.commit()

        enqueue_login_event(
            "logout",
            admin.username,
            meta,
            headers=headers,
            status=200,
            path="/api/auth/oidc/logout",
            method="POST",
        )

    response.delete_cookie(OIDC_TX_COOKIE, path="/")
    response.delete_cookie(OIDC_BIND_COOKIE, path="/")
    response.delete_cookie(OIDC_EXCHANGE_COOKIE, path="/")
    response.headers["Cache-Control"] = "no-store"

    logout_url: str | None = None
    if settings.oidc_configured and (id_token_hint or has_oidc_binding):
        origin = resolve_public_origin(request, settings=settings)
        post_logout_redirect_uri = f"{origin}/login?logged_out=1"
        logout_url = await build_idp_logout_url(
            id_token_hint=id_token_hint,
            post_logout_redirect_uri=post_logout_redirect_uri,
            settings=settings,
        )

    return OidcLogoutResponse(ok=True, logout_url=logout_url)


@router.post("/api/auth/oidc/backchannel-logout")
async def oidc_backchannel_logout(
    request: Request,
    logout_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """接收统一身份中心 OIDC Back-Channel Logout 1.0 反向登出回调。"""
    settings = get_settings()
    no_store = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if not settings.oidc_configured:
        return JSONResponse({"detail": "OIDC 未配置"}, status_code=400, headers=no_store)

    token = (logout_token or "").strip()
    if not token:
        return JSONResponse({"detail": "缺少 logout_token"}, status_code=400, headers=no_store)

    try:
        claims = await verify_logout_token(token, settings=settings)
    except OidcError as error:
        return JSONResponse({"detail": error.message, "error": error.code}, status_code=400, headers=no_store)

    affected_usernames = apply_backchannel_logout(
        db,
        oidc_issuer=str(claims["iss"]),
        oidc_sub=str(claims["sub"]) if isinstance(claims.get("sub"), str) else None,
        oidc_sid=str(claims["sid"]) if isinstance(claims.get("sid"), str) else None,
    )
    db.commit()

    meta = _request_meta(request)
    headers = dict(request.headers)
    for username in affected_usernames:
        enqueue_login_event(
            "oidc_backchannel_logout",
            username,
            meta,
            headers=headers,
            status=200,
            path="/api/auth/oidc/backchannel-logout",
            method="POST",
        )

    return JSONResponse({"ok": True}, status_code=200, headers=no_store)


@router.post("/api/auth/oidc/refresh", response_model=OidcLoginResponse)
async def oidc_refresh(
    authorization: str | None = Header(default=None),
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> OidcLoginResponse:
    """主动轮换 OIDC refresh_token 并续签本地令牌。"""
    settings = get_settings()
    if not settings.oidc_configured:
        raise HTTPException(status_code=400, detail="OIDC 未启用")
    sid = extract_token_sid(authorization)
    if not sid:
        raise HTTPException(status_code=400, detail="当前登录态不是 OIDC 会话")
    try:
        refreshed = await refresh_oidc_session(db, sid, settings=settings)
    except OidcError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    return OidcLoginResponse(
        token=create_access_token(admin, sid=refreshed.id),
        username=admin.username,
        home_path=resolve_home(db, admin),
        next_path="/",
        oidc_session=True,
    )
