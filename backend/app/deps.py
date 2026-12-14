from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
from fastapi import Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.clock import utcnow
from app.config import get_settings
from app.crypto import hash_api_key
from app.db import get_db
from app.models import Admin, ApiKey, ApiKeyAccount, OidcSession


def create_access_token(admin: Admin, *, sid: str | None = None) -> str:
    settings = get_settings()
    expire = datetime.now(UTC) + timedelta(hours=int(settings.session_expire_hours))
    payload: dict[str, object] = {
        "sub": admin.username,
        "ver": int(admin.token_version or 0),
        "exp": expire,
    }
    if sid:
        payload["sid"] = sid
    return jwt.encode(payload, settings.app_secret_key, algorithm="HS256")


def extract_token_sid(authorization: str | None) -> str | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.app_secret_key,
            algorithms=["HS256"],
            options={"verify_exp": False},
        )
    except jwt.PyJWTError:
        return None
    sid = payload.get("sid")
    return str(sid) if isinstance(sid, str) and sid else None


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"})


def get_current_admin(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> Admin:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise _unauthorized("未登录")
    token = authorization.split(" ", 1)[1].strip()
    settings = get_settings()
    try:
        payload = jwt.decode(token, settings.app_secret_key, algorithms=["HS256"])
    except jwt.PyJWTError as error:
        raise _unauthorized("登录已失效") from error
    username = payload.get("sub")
    if not username:
        raise _unauthorized("登录已失效")
    admin = db.scalar(select(Admin).where(Admin.username == username))
    if admin is None:
        raise _unauthorized("账号不存在")
    if not bool(admin.is_enabled):
        raise _unauthorized("账号已停用")
    token_version = int(payload.get("ver") or 0)
    if token_version != int(admin.token_version or 0):
        raise _unauthorized("登录已失效")
    sid = payload.get("sid")
    if isinstance(sid, str) and sid:
        oidc_session = db.get(OidcSession, sid)
        now = utcnow()
        if (
            oidc_session is None
            or oidc_session.local_user_id != admin.id
            or oidc_session.revoked_at is not None
            or oidc_session.expires_at <= now
        ):
            raise _unauthorized("登录已失效")
    return admin


def admin_role_view(db: Session, admin: Admin) -> tuple[dict[str, object] | None, list[str]]:
    """当前账号的角色信息与权限列表（`/api/admin/me` 使用）。"""
    from app.models import Role
    from app.permissions import WILDCARD
    from app.services.permission_guard import parse_permissions

    if not admin.role_id:
        return None, [WILDCARD]
    role = db.get(Role, admin.role_id)
    if role is None:
        return None, []
    permissions = parse_permissions(role.permissions_json)
    if role.builtin:
        permissions = {WILDCARD}
    return {"id": role.id, "name": role.name, "builtin": bool(role.builtin)}, sorted(permissions)


def extract_raw_api_key(
    authorization: str | None = None,
    x_api_key: str | None = None,
) -> str | None:
    if x_api_key:
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return None


def resolve_api_key(db: Session, raw_key: str | None) -> ApiKey | None:
    if not raw_key:
        return None
    digest = hash_api_key(raw_key)
    return db.scalar(
        select(ApiKey)
        .options(
            joinedload(ApiKey.account),
            selectinload(ApiKey.account_links).selectinload(ApiKeyAccount.account),
        )
        .where(ApiKey.key_hash == digest)
    )
