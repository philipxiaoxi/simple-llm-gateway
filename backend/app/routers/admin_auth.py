
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.config import get_settings
from app.crypto import hash_password, verify_password
from app.db import get_db
from app.deps import admin_role_view, create_access_token, get_current_admin
from app.login_gate import LoginLocked, login_gate
from app.models import Admin, AdminPreference, UserOidcBinding
from app.nav_tabs import clear_custom, resolve_for_admin, resolve_home, save_custom
from app.schemas import (
    AdminUpdateRequest,
    LoginRequest,
    LoginResponse,
    MeOut,
    MeRoleOut,
    NavTabsOut,
    NavTabsUpdate,
    OidcBindingOut,
    OidcBindingStatusOut,
    PreferencesOut,
    PreferencesUpdate,
)
from app.services.client_meta import client_meta
from app.services.oidc import normalize_issuer, revoke_user_oidc_sessions
from app.services.security_audit import enqueue_login_event, record_auth_failure

router = APIRouter(prefix="/api/admin", tags=["admin-auth"])


def _request_meta(request: Request) -> dict[str, str | None]:
    return client_meta(
        dict(request.headers),
        peer=request.client.host if request.client else None,
    )


@router.post("/login", response_model=LoginResponse)
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)) -> LoginResponse:
    meta = _request_meta(request)
    headers = dict(request.headers)
    client = meta.get("client_ip") or (request.client.host if request.client else "unknown")
    try:
        login_gate.check(client)
    except LoginLocked as error:
        enqueue_login_event(
            "login_locked", payload.username, meta,
            severity="warn", attempted_password=payload.password, headers=headers, status=429,
        )
        raise HTTPException(
            status_code=429,
            detail="登录失败次数过多，请稍后再试",
            headers={"Retry-After": str(error.retry_after)},
        ) from error
    admin = db.scalar(select(Admin).where(Admin.username == payload.username))
    if admin is not None and not bool(admin.is_enabled):
        enqueue_login_event(
            "login_disabled", payload.username, meta,
            severity="warn", attempted_password=payload.password, headers=headers, status=403,
        )
        raise HTTPException(status_code=403, detail="账号已停用")
    if admin is None or not verify_password(payload.password, admin.password_hash):
        login_gate.fail(client)
        enqueue_login_event(
            "login_failure", payload.username, meta,
            attempted_password=payload.password, headers=headers, status=401,
        )
        record_auth_failure(meta.get("client_ip"))
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    login_gate.succeed(client)
    enqueue_login_event("login_success", admin.username, meta, headers=headers, status=200)
    admin.last_login_at = utcnow()
    return LoginResponse(
        token=create_access_token(admin),
        username=admin.username,
        home_path=resolve_home(db, admin),
    )


@router.get("/me", response_model=MeOut)
def me(admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)) -> MeOut:
    role, permissions = admin_role_view(db, admin)
    return MeOut(
        username=admin.username,
        role=MeRoleOut(**role) if role else None,
        permissions=permissions,
    )


@router.patch("/me", response_model=LoginResponse)
def update_me(
    payload: AdminUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
) -> LoginResponse:
    if not verify_password(payload.current_password, admin.password_hash):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    new_username = (payload.username or "").strip()
    new_password = payload.password or ""
    if not new_username and not new_password:
        raise HTTPException(status_code=400, detail="请填写新用户名或新密码")
    changed = False
    if new_username:
        clash = db.scalar(select(Admin).where(Admin.username == new_username, Admin.id != admin.id))
        if clash is not None:
            raise HTTPException(status_code=400, detail="用户名已被占用")
        admin.username = new_username
        changed = True
    if new_password:
        if len(new_password) < 8:
            raise HTTPException(status_code=400, detail="新密码至少 8 位")
        admin.password_hash = hash_password(new_password)
        admin.token_version = int(admin.token_version or 0) + 1
        changed = True
    if changed:
        enqueue_login_event(
            "admin_credential_change",
            admin.username,
            _request_meta(request),
            severity="warn",
            headers=dict(request.headers),
            status=200,
            path="/api/admin/me",
            method="PATCH",
        )
    return LoginResponse(token=create_access_token(admin), username=admin.username)


@router.get("/me/nav-tabs", response_model=NavTabsOut)
def my_nav_tabs(admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)) -> NavTabsOut:
    return NavTabsOut(**resolve_for_admin(db, admin))


@router.put("/me/nav-tabs", response_model=NavTabsOut)
def update_my_nav_tabs(
    payload: NavTabsUpdate,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> NavTabsOut:
    save_custom(db, admin, payload.paths)
    return NavTabsOut(**resolve_for_admin(db, admin))


@router.delete("/me/nav-tabs", response_model=NavTabsOut)
def reset_my_nav_tabs(admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)) -> NavTabsOut:
    clear_custom(db, admin.id)
    return NavTabsOut(**resolve_for_admin(db, admin))

def _preference(db: Session, admin: Admin, create: bool = False) -> AdminPreference | None:
    row = db.scalar(select(AdminPreference).where(AdminPreference.admin_id == admin.id))
    if row is None and create:
        row = AdminPreference(admin_id=admin.id, theme="system")
        db.add(row)
    return row


def _preference_list(row: AdminPreference | None, raw_json: str | None) -> list[str]:
    if row is None or not raw_json:
        return []
    try:
        loaded = json.loads(raw_json)
    except (TypeError, ValueError):
        return []
    if not isinstance(loaded, list):
        return []
    return [item for item in loaded if isinstance(item, str)]


def _preference_favorites(row: AdminPreference | None) -> list[str]:
    return _preference_list(row, row.mcp_favorites_json if row is not None else None)


def _preference_nav_favorites(row: AdminPreference | None) -> list[str]:
    return _preference_list(row, row.nav_favorites_json if row is not None else None)


@router.get("/me/preferences", response_model=PreferencesOut)
def my_preferences(admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)) -> PreferencesOut:
    row = _preference(db, admin)
    return PreferencesOut(
        theme=row.theme if row is not None else "system",
        mcp_favorites=_preference_favorites(row),
        nav_favorites=_preference_nav_favorites(row),
    )


@router.put("/me/preferences", response_model=PreferencesOut)
def update_my_preferences(
    payload: PreferencesUpdate,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> PreferencesOut:
    row = _preference(db, admin, create=True)
    if row is None:
        raise HTTPException(status_code=500, detail="偏好设置写入失败")
    if payload.theme is not None:
        row.theme = payload.theme
    if payload.mcp_favorites is not None:
        row.mcp_favorites_json = json.dumps(payload.mcp_favorites, ensure_ascii=False)
    if payload.nav_favorites is not None:
        row.nav_favorites_json = json.dumps(payload.nav_favorites, ensure_ascii=False)
    row.updated_at = utcnow()
    db.commit()
    return PreferencesOut(
        theme=row.theme,
        mcp_favorites=_preference_favorites(row),
        nav_favorites=_preference_nav_favorites(row),
    )


@router.get("/me/oidc", response_model=OidcBindingStatusOut)
def my_oidc_binding(admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)) -> OidcBindingStatusOut:
    settings = get_settings()
    issuer = normalize_issuer(settings.oidc_issuer) if settings.oidc_issuer else ""
    binding: UserOidcBinding | None = None
    if issuer:
        binding = db.scalar(
            select(UserOidcBinding).where(
                UserOidcBinding.oidc_issuer == issuer,
                UserOidcBinding.local_user_id == admin.id,
            )
        )
    if binding is None:
        binding = db.scalar(
            select(UserOidcBinding)
            .where(UserOidcBinding.local_user_id == admin.id)
            .order_by(UserOidcBinding.created_at.desc())
        )
    return OidcBindingStatusOut(
        oidc_enabled=settings.oidc_configured,
        bound=binding is not None,
        binding=(
            OidcBindingOut(
                oidc_issuer=binding.oidc_issuer,
                oidc_sub=binding.oidc_sub,
                oidc_username=binding.oidc_username,
                oidc_name=binding.oidc_name,
                oidc_email=binding.oidc_email,
                oidc_role=binding.oidc_role,
                created_at=binding.created_at,
                updated_at=binding.updated_at,
            )
            if binding is not None
            else None
        ),
    )


@router.delete("/me/oidc", response_model=LoginResponse)
def unbind_my_oidc(
    request: Request,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> LoginResponse:
    bindings = db.scalars(
        select(UserOidcBinding).where(UserOidcBinding.local_user_id == admin.id)
    ).all()
    if not bindings:
        raise HTTPException(status_code=404, detail="当前账号尚未绑定统一身份")
    for binding in bindings:
        db.delete(binding)
    revoke_user_oidc_sessions(db, admin.id)
    db.commit()
    enqueue_login_event(
        "oidc_unbind",
        admin.username,
        _request_meta(request),
        severity="warn",
        headers=dict(request.headers),
        status=200,
        path="/api/admin/me/oidc",
        method="DELETE",
    )
    return LoginResponse(
        token=create_access_token(admin),
        username=admin.username,
        home_path=resolve_home(db, admin),
    )
