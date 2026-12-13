from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, joinedload

from app.clock import utcnow
from app.config import get_settings
from app.crypto import encrypt_secret
from app.db import get_db
from app.deps import get_current_admin
from app.models import Admin, GatewayAgentRoute, OAuthState, RequestLog, UpstreamAccount
from app.providers import get_provider, is_quota_only, list_providers
from app.providers.base import QUOTA_ONLY_MESSAGE
from app.providers.quota_adapters import QUOTA_MODE_NONE, normalize_quota_mode
from app.schemas import (
    AccountCreate,
    AccountExportRequest,
    AccountImportRequest,
    AccountOut,
    AccountUpdate,
    AccountUsageOut,
    CustomModelCreate,
    ModelOverrideUpdate,
    PinnedAccountsOrder,
    ProviderOut,
)
from app.serializers import account_to_out
from app.services.account_refs import collect_account_usage, detach_account_refs
from app.services.account_transfer import export_accounts, import_accounts
from app.services.header_spoof import default_header_spoof, normalize_header_spoof
from app.services.key_models import ensure_account_prefix, normalize_model_prefix, unbind_account_keys
from app.services.model_caps import (
    LOCAL_MODEL_SOURCES,
    apply_model_override,
    dump_model_records,
    ensure_model_record,
    find_model_record,
    parse_model_records,
    serialize_record,
)
from app.services.permission_guard import has_permission, permission_denied, permissions_for_admin
from app.services.probe import list_account_models, probe_account
from app.services.quota import refresh_quota

router = APIRouter(prefix="/api/admin", tags=["admin-accounts"], dependencies=[Depends(get_current_admin)])


@router.get("/providers", response_model=list[ProviderOut])
def admin_list_providers() -> list[ProviderOut]:
    return [
        ProviderOut(
            id=provider.id,
            label=provider.label,
            auth_type=provider.auth_type,
            base_url=provider.default_base_url,
            supports_quota=provider.supports_quota(),
            supports_custom_quota=provider.supports_custom_quota(),
            models=list(provider.default_models),
        )
        for provider in list_providers()
    ]


@router.get("/accounts", response_model=list[AccountOut])
def list_accounts(include_agent: bool = Query(default=False), db: Session = Depends(get_db)) -> list[AccountOut]:
    statement = (
        select(UpstreamAccount)
        .options(joinedload(UpstreamAccount.oauth_token))
        .order_by(UpstreamAccount.pinned.desc(), UpstreamAccount.pin_order, UpstreamAccount.id)
    )
    if not include_agent:
        statement = statement.where(UpstreamAccount.source == "upstream")
    rows = db.scalars(statement).all()
    return [account_to_out(row) for row in rows]


@router.post("/accounts", response_model=AccountOut)
def create_account(
    payload: AccountCreate,
    db: Session = Depends(get_db),
    _: Admin = Depends(get_current_admin),
) -> AccountOut:
    try:
        provider = get_provider(payload.provider)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    encrypted = None
    if payload.api_key:
        encrypted = encrypt_secret(payload.api_key, get_settings().app_secret_key)
    quota_mode = QUOTA_MODE_NONE
    quota_token_encrypted = None
    quota_user_id = None
    quota_base_url = None
    if provider.supports_custom_quota():
        quota_mode = normalize_quota_mode(payload.quota_mode)
        if payload.quota_token and payload.quota_token.strip():
            quota_token_encrypted = encrypt_secret(payload.quota_token.strip(), get_settings().app_secret_key)
        quota_user_id = (payload.quota_user_id or "").strip() or None
        quota_base_url = (payload.quota_base_url or "").strip() or None
    account = UpstreamAccount(
        name=payload.name,
        provider=payload.provider,
        source="upstream",
        auth_type=provider.auth_type,
        base_url=(payload.base_url or "").strip() or provider.default_base_url,
        website_url=(payload.website_url or "").strip() or None,
        api_key_encrypted=encrypted,
        quota_mode=quota_mode,
        quota_token_encrypted=quota_token_encrypted,
        quota_user_id=quota_user_id,
        quota_base_url=quota_base_url,
        status=payload.status,
        risk_level=payload.risk_level,
        updated_at=utcnow(),
    )
    try:
        account.model_prefix = normalize_model_prefix(payload.model_prefix)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if payload.header_spoof is None:
        account.header_spoof = default_header_spoof(provider.id)
    else:
        account.header_spoof = payload.header_spoof
    db.add(account)
    db.flush()
    ensure_account_prefix(account)
    initial_quota = provider.initial_quota()
    if initial_quota is not None:
        provider.store_quota(account, initial_quota)
    return account_to_out(account)


@router.post("/accounts/export")
def export_upstream_accounts(payload: AccountExportRequest, db: Session = Depends(get_db)) -> dict:
    try:
        return export_accounts(db, payload.password)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/accounts/import")
def import_upstream_accounts(payload: AccountImportRequest, db: Session = Depends(get_db)) -> dict[str, int]:
    try:
        return import_accounts(db, payload.password, payload.payload)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.put("/accounts/pinned-order", response_model=dict[str, bool])
def reorder_pinned_accounts(
    payload: PinnedAccountsOrder,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    """按传入顺序重排置顶账号；只允许调整已置顶的账号。"""
    if not payload.account_ids:
        return {"ok": True}
    if len(set(payload.account_ids)) != len(payload.account_ids):
        raise HTTPException(status_code=400, detail="账号顺序里有重复项")
    rows = {
        account.id: account
        for account in db.scalars(
            select(UpstreamAccount).where(UpstreamAccount.id.in_(payload.account_ids))
        ).all()
    }
    missing = [account_id for account_id in payload.account_ids if account_id not in rows]
    if missing:
        raise HTTPException(status_code=404, detail=f"账号不存在：{missing[0]}")
    unpinned = [account_id for account_id in payload.account_ids if not rows[account_id].pinned]
    if unpinned:
        raise HTTPException(status_code=400, detail="只能调整置顶账号的顺序")
    now = utcnow()
    for index, account_id in enumerate(payload.account_ids, start=1):
        account = rows[account_id]
        account.pin_order = index
        account.updated_at = now
    db.commit()
    return {"ok": True}


@router.get("/accounts/{account_id}", response_model=AccountOut)
def get_account(
    account_id: int,
    reveal: bool = Query(default=False),
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> AccountOut:
    if reveal and not has_permission(permissions_for_admin(db, admin), "accounts:update"):
        raise permission_denied("accounts:update")
    account = _get_account(db, account_id)
    return account_to_out(account, reveal=reveal)


@router.patch("/accounts/{account_id}", response_model=AccountOut)
def update_account(
    account_id: int,
    payload: AccountUpdate,
    db: Session = Depends(get_db),
) -> AccountOut:
    account = _get_account(db, account_id)
    provider_changed = False
    if payload.provider is not None and payload.provider != account.provider:
        try:
            target = get_provider(payload.provider)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        provider_changed = True
        account.provider = target.id
        account.auth_type = target.auth_type
        account.base_url = (payload.base_url or "").strip() or target.default_base_url
        if payload.header_spoof is None:
            account.header_spoof = default_header_spoof(target.id)
        # 模型列表与探测结果都是供应商相关的，切换后清空等重新拉取
        account.models_json = None
        account.models_updated_at = None
        account.last_probe_ok = None
        account.last_probe_latency_ms = None
        account.last_probe_message = None
        account.last_probe_at = None
    if payload.name is not None:
        account.name = payload.name
    if payload.base_url is not None and not provider_changed:
        stripped = payload.base_url.strip()
        if stripped:
            account.base_url = stripped
    if payload.website_url is not None:
        account.website_url = payload.website_url.strip() or None
    if payload.status is not None:
        account.status = payload.status
    if payload.risk_level is not None:
        account.risk_level = payload.risk_level
    if payload.api_key:
        account.api_key_encrypted = encrypt_secret(payload.api_key, get_settings().app_secret_key)
    effective_provider = get_provider(account.provider)
    if effective_provider.supports_custom_quota():
        if payload.quota_mode is not None:
            next_quota_mode = normalize_quota_mode(payload.quota_mode)
            if next_quota_mode != account.quota_mode:
                account.quota_mode = next_quota_mode
                account.quota_json = None
                account.quota_updated_at = None
        if payload.clear_quota_token:
            account.quota_token_encrypted = None
        elif payload.quota_token and payload.quota_token.strip():
            account.quota_token_encrypted = encrypt_secret(
                payload.quota_token.strip(), get_settings().app_secret_key
            )
        if "quota_user_id" in payload.model_fields_set:
            account.quota_user_id = (payload.quota_user_id or "").strip() or None
        if "quota_base_url" in payload.model_fields_set:
            account.quota_base_url = (payload.quota_base_url or "").strip() or None
    elif provider_changed:
        account.quota_mode = QUOTA_MODE_NONE
        account.quota_token_encrypted = None
        account.quota_user_id = None
        account.quota_base_url = None
        account.quota_json = None
        account.quota_updated_at = None
    if "model_prefix" in payload.model_fields_set:
        try:
            prefix = normalize_model_prefix(payload.model_prefix)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        account.model_prefix = prefix or ensure_account_prefix(account)
    if payload.header_spoof is not None:
        account.header_spoof = normalize_header_spoof(payload.header_spoof)
    if payload.pinned is not None:
        if payload.pinned and not account.pinned:
            # 新置顶的账号追加到末尾，避免插到用户已排好的顺序前面
            current_max = db.scalar(select(func.max(UpstreamAccount.pin_order))) or 0
            account.pin_order = int(current_max) + 1
        elif not payload.pinned:
            account.pin_order = 0
        account.pinned = payload.pinned
    account.updated_at = utcnow()
    return account_to_out(account)


@router.get("/accounts/{account_id}/usage", response_model=AccountUsageOut)
def get_account_usage(account_id: int, db: Session = Depends(get_db)) -> AccountUsageOut:
    account = _get_account(db, account_id)
    return collect_account_usage(db, account)


@router.delete("/accounts/{account_id}")
def delete_account(account_id: int, db: Session = Depends(get_db)) -> dict[str, bool]:
    account = _get_account(db, account_id)
    unbind_account_keys(db, account)
    detach_account_refs(db, account_id)
    db.execute(
        update(RequestLog)
        .where(RequestLog.account_id == account_id)
        .values(
            account_name=func.coalesce(RequestLog.account_name, account.name),
            account_source=func.coalesce(RequestLog.account_source, account.source),
        )
    )
    if account.oauth_token is not None:
        db.delete(account.oauth_token)
    db.execute(delete(OAuthState).where(OAuthState.account_id == account_id))
    db.delete(account)
    return {"ok": True}


@router.post("/accounts/{account_id}/probe")
async def probe(account_id: int, db: Session = Depends(get_db)) -> dict:
    account = _get_model_account(db, account_id)
    return await probe_account(account)


@router.post("/accounts/{account_id}/quota")
async def quota(account_id: int, db: Session = Depends(get_db)) -> dict:
    account = _get_account(db, account_id)
    return await refresh_quota(account)


@router.post("/accounts/{account_id}/models")
async def models(account_id: int, db: Session = Depends(get_db)) -> dict:
    account = _get_model_account(db, account_id)
    result = await list_account_models(account)
    if result["ok"]:
        _sync_agent_route(db, account)
    return result


@router.post("/accounts/{account_id}/models/custom")
def add_account_model(account_id: int, payload: CustomModelCreate, db: Session = Depends(get_db)) -> dict:
    """手工补录上游 /models 未返回的模型（如向量模型）。"""
    account = _get_model_account(db, account_id)
    records = parse_model_records(account.models_json)
    try:
        records, record, created = ensure_model_record(records, payload.id)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if created:
        account.models_json = dump_model_records(records)
        _sync_agent_route(db, account)
    return {"created": created, "model": serialize_record(record)}


@router.delete("/accounts/{account_id}/models/custom/{model_id:path}")
def remove_account_model(account_id: int, model_id: str, db: Session = Depends(get_db)) -> dict:
    """删除手工添加的模型；上游模型请用启用开关隐藏，刷新时会重新出现。"""
    account = _get_model_account(db, account_id)
    records = parse_model_records(account.models_json)
    record = find_model_record(records, model_id)
    if record is None:
        raise HTTPException(status_code=404, detail="模型不存在")
    if record.auto.source not in LOCAL_MODEL_SOURCES:
        raise HTTPException(status_code=400, detail="上游模型请用启用开关隐藏")
    account.models_json = dump_model_records([item for item in records if item.id != record.id])
    _sync_agent_route(db, account)
    return {"removed": True, "id": record.id}


@router.patch("/accounts/{account_id}/models/{model_id:path}")
def update_account_model(
    account_id: int,
    model_id: str,
    payload: ModelOverrideUpdate,
    db: Session = Depends(get_db),
) -> dict:
    account = _get_model_account(db, account_id)
    records = parse_model_records(account.models_json)
    try:
        records = apply_model_override(records, model_id, payload.model_dump(exclude_unset=True))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    account.models_json = dump_model_records(records)
    _sync_agent_route(db, account)
    updated = next(record for record in records if record.id == model_id)
    return serialize_record(updated)


def _sync_agent_route(db: Session, account: UpstreamAccount) -> None:
    if account.source != "agent" or not account.agent_route_id:
        return
    route = db.scalar(select(GatewayAgentRoute).where(GatewayAgentRoute.route_id == account.agent_route_id))
    if route is not None:
        route.models_json = account.models_json
        route.models_updated_at = account.models_updated_at


def _get_model_account(db: Session, account_id: int) -> UpstreamAccount:
    account = _get_account(db, account_id)
    if is_quota_only(account.provider):
        raise HTTPException(status_code=403, detail=QUOTA_ONLY_MESSAGE)
    return account


def _get_account(db: Session, account_id: int) -> UpstreamAccount:
    account = db.scalar(
        select(UpstreamAccount)
        .options(
            joinedload(UpstreamAccount.oauth_token),
            joinedload(UpstreamAccount.api_keys),
            joinedload(UpstreamAccount.key_links),
        )
        .where(UpstreamAccount.id == account_id)
    )
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    return account
