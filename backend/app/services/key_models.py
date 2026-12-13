from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.models import ApiKey, ApiKeyAccount, ModelAlias, UpstreamAccount
from app.providers import is_quota_only
from app.providers.base import QUOTA_ONLY_MESSAGE
from app.services.gateway_rate_limit import invalidate_gateway_key
from app.services.model_caps import ModelRecord, parse_model_records, serialize_record

PREFIX_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
PREFIX_ERROR = "模型前缀仅允许字母、数字、下划线和短横线，最长 32 位，且不能以符号开头"

ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")
ALIAS_ERROR = "别名仅允许字母、数字和 . _ / -，以字母或数字开头，最长 64 位"


class AliasConflict(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class CatalogEntry:
    public_id: str
    raw_id: str
    account: UpstreamAccount
    record: ModelRecord | None = None


@dataclass(frozen=True)
class ModelResolution:
    """请求时的模型解析结果：客户端请求名 →（可选别名）→ 公开模型名。

    与改写后的上游模型名（body["model"] = raw_id）一起落到 request_logs，
    详情页直接展示，不再依赖当前映射反查。
    """

    requested: str
    alias: str | None = None
    public_id: str | None = None


def slug_model_prefix(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", (name or "").strip())
    slug = re.sub(r"[-_]{2,}", "-", slug).strip("-_")
    slug = slug[:32].strip("-_")
    if not slug or not PREFIX_PATTERN.match(slug):
        return ""
    return slug


def default_model_prefix(name: str, account_id: int) -> str:
    slug = slug_model_prefix(name)
    if slug:
        return slug
    return f"acc-{account_id}"


def normalize_model_prefix(value: str | None) -> str | None:
    if value is None:
        return None
    trimmed = str(value).strip()
    if not trimmed:
        return None
    if "/" in trimmed or not PREFIX_PATTERN.match(trimmed):
        raise ValueError(PREFIX_ERROR)
    return trimmed


def ensure_account_prefix(account: UpstreamAccount) -> str:
    current = (account.model_prefix or "").strip()
    if current:
        account.model_prefix = current
        return current
    prefix = default_model_prefix(account.name, int(account.id))
    account.model_prefix = prefix
    return prefix


def bound_accounts(api_key: ApiKey) -> list[UpstreamAccount]:
    links = list(api_key.account_links or [])
    links.sort(key=lambda item: item.sort_order)
    accounts = [link.account for link in links if link.account is not None]
    if accounts:
        return accounts
    if api_key.account is not None:
        return [api_key.account]
    return []


def active_bound_accounts(api_key: ApiKey) -> list[UpstreamAccount]:
    return [account for account in bound_accounts(api_key) if is_account_available(account)]


def is_account_available(account: UpstreamAccount) -> bool:
    if account.status != "active" or is_quota_only(account.provider):
        return False
    if getattr(account, "source", None) == "agent" and account.agent_route_id:
        from app.services.local_agent_relay import local_agent_relay

        return local_agent_relay.is_agent_online_for_route(account.agent_route_id)
    return True


def account_prefix(account: UpstreamAccount) -> str:
    current = (account.model_prefix or "").strip()
    if current:
        return current
    return default_model_prefix(account.name, int(account.id))


def _append_catalog_entry(
    entries: list[CatalogEntry],
    occupied: set[str],
    account: UpstreamAccount,
    record: ModelRecord,
) -> None:
    raw_id = record.id
    prefix = account_prefix(account)
    if raw_id not in occupied:
        public_id = raw_id
    else:
        public_id = f"{prefix}/{raw_id}"
        if public_id in occupied:
            public_id = f"{prefix}-{account.id}/{raw_id}"
    occupied.add(public_id)
    entries.append(CatalogEntry(public_id=public_id, raw_id=raw_id, account=account, record=record))


def build_model_catalog(api_key: ApiKey, *, include_disabled: bool = False) -> list[CatalogEntry]:
    accounts = active_bound_accounts(api_key)
    occupied: set[str] = set()
    entries: list[CatalogEntry] = []
    pending_disabled: list[tuple[UpstreamAccount, ModelRecord]] = []
    for account in accounts:
        records = parse_model_records(account.models_json)
        if not records:
            continue
        for record in records:
            if not record.enabled:
                pending_disabled.append((account, record))
                continue
            _append_catalog_entry(entries, occupied, account, record)
    if include_disabled:
        for account, record in pending_disabled:
            _append_catalog_entry(entries, occupied, account, record)
    return entries


def resolve_model(
    catalog: list[CatalogEntry],
    public_id: str,
    *,
    single_account: UpstreamAccount | None = None,
) -> CatalogEntry | None:
    model = (public_id or "").strip()
    if not model:
        return None
    for entry in catalog:
        if entry.public_id == model:
            return entry
    if single_account is not None and not catalog:
        return CatalogEntry(public_id=model, raw_id=model, account=single_account)
    return None


def public_model_ids(api_key: ApiKey) -> list[str]:
    return [entry.public_id for entry in build_model_catalog(api_key)]


def public_model_entries(api_key: ApiKey) -> list[dict]:
    """可用模型 + 归属账号，供前端在选择器里按上游账号分组展示。"""
    accounts = bound_accounts(api_key)
    indexes = {account.id: index for index, account in enumerate(accounts)}
    return [
        {
            "id": entry.public_id,
            "raw_id": entry.raw_id,
            "account_id": entry.account.id,
            "account_name": entry.account.name,
            "account_source": entry.account.source,
            "provider": entry.account.provider,
            "account_index": indexes.get(entry.account.id, 0),
        }
        for entry in build_model_catalog(api_key)
    ]


def _model_account(api_key: ApiKey, public_id: str) -> UpstreamAccount | None:
    for entry in build_model_catalog(api_key, include_disabled=True):
        if entry.public_id == public_id:
            return entry.account
    # 账号停用后其模型不在可用目录里，退回扫描已绑定账号（含不可用）找回原归属
    for account in bound_accounts(api_key):
        prefix = account_prefix(account)
        for record in parse_model_records(account.models_json):
            raw = record.id
            if public_id in (raw, f"{prefix}/{raw}", f"{prefix}-{account.id}/{raw}"):
                return account
    return None


def serialize_aliases(api_key: ApiKey) -> list[dict]:
    """别名 + 目标模型的归属账号；模型已失效时标记 available=False 供前端高亮。"""
    catalog = {entry.public_id: entry for entry in build_model_catalog(api_key)}
    accounts = bound_accounts(api_key)
    indexes = {account.id: index for index, account in enumerate(accounts)}
    result: list[dict] = []
    for row in sorted(api_key.aliases or [], key=lambda item: item.id):
        entry = catalog.get(row.model_public_id)
        account = entry.account if entry is not None else _model_account(api_key, row.model_public_id)
        result.append(
            {
                "alias": row.alias,
                "model": row.model_public_id,
                "account_id": account.id if account is not None else None,
                "account_name": account.name if account is not None else None,
                "account_source": account.source if account is not None else None,
                "provider": account.provider if account is not None else None,
                "account_index": indexes.get(account.id, 0) if account is not None else 0,
                "available": entry is not None,
            }
        )
    return result


def find_alias(db: Session, api_key_id: int, alias: str) -> ModelAlias | None:
    return db.scalar(select(ModelAlias).where(ModelAlias.api_key_id == api_key_id, ModelAlias.alias == alias))


def resolve_alias_public_id(db: Session, api_key_id: int, alias: str) -> str | None:
    row = find_alias(db, api_key_id, alias)
    return row.model_public_id if row is not None else None


def rename_model_alias(db: Session, api_key: ApiKey, old_alias: str, new_alias: str) -> ModelAlias:
    old_name = (old_alias or "").strip()
    new_name = (new_alias or "").strip()
    row = find_alias(db, api_key.id, old_name)
    if row is None:
        raise AliasConflict(404, "别名不存在")
    if new_name == old_name:
        return row
    if not ALIAS_PATTERN.match(new_name):
        raise AliasConflict(400, ALIAS_ERROR)
    catalog_ids = {entry.public_id for entry in build_model_catalog(api_key, include_disabled=True)}
    if new_name in catalog_ids:
        raise AliasConflict(400, "别名不能与可用模型同名")
    if find_alias(db, api_key.id, new_name) is not None:
        raise AliasConflict(400, f"别名 {new_name} 已存在")
    row.alias = new_name
    row.updated_at = utcnow()
    return row


def public_model_records(api_key: ApiKey) -> list[dict]:
    items: list[dict] = []
    for entry in build_model_catalog(api_key):
        if entry.record is None:
            items.append({"id": entry.public_id})
            continue
        payload = serialize_record(entry.record)
        payload["id"] = entry.public_id
        items.append(payload)
    return items


def replace_key_accounts(db: Session, item: ApiKey, account_ids: list[int]) -> list[UpstreamAccount]:
    unique_ids: list[int] = []
    seen: set[int] = set()
    for account_id in account_ids:
        if account_id in seen:
            continue
        seen.add(account_id)
        unique_ids.append(account_id)
    if not unique_ids:
        raise ValueError("请至少绑定一个上游账号")
    accounts: list[UpstreamAccount] = []
    for account_id in unique_ids:
        account = db.get(UpstreamAccount, account_id)
        if account is None:
            raise ValueError("上游账号不存在")
        if is_quota_only(account.provider):
            raise ValueError(QUOTA_ONLY_MESSAGE)
        accounts.append(account)
    item.account_links.clear()
    db.flush()
    for index, account in enumerate(accounts):
        item.account_links.append(ApiKeyAccount(account_id=account.id, sort_order=index, account=account))
    item.account_id = accounts[0].id
    item.account = accounts[0]
    return accounts


def unbind_account_keys(db: Session, account: UpstreamAccount) -> None:
    affected_keys = {link.api_key for link in account.key_links}
    affected_keys.update(account.api_keys)
    for api_key in affected_keys:
        remaining = [link for link in api_key.account_links if link.account_id != account.id]
        for link in list(api_key.account_links):
            if link.account_id == account.id:
                db.delete(link)
        db.flush()
        remaining.sort(key=lambda link: link.sort_order)
        if remaining:
            api_key.account_id = remaining[0].account_id
            api_key.account = remaining[0].account
        else:
            api_key.account_id = None
            api_key.account = None
            api_key.status = "disabled"
            invalidate_gateway_key(api_key.key_hash)
