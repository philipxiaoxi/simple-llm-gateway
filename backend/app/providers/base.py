from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx
import litellm

from app.clock import utcnow
from app.config import get_settings
from app.models import UpstreamAccount
from app.services.credentials import (
    CredentialError,
    get_quota_credential,
    get_upstream_credential,
    require_upstream_credential,
)
from app.services.header_spoof import spoof_headers
from app.services.model_caps import (
    dump_model_records,
    enrich_model_records,
    extract_model_entries,
    load_catalog_index,
    serialize_record,
)

GENERIC_QUOTA_UNSUPPORTED = "通用供应商不支持查询余额"
QUOTA_ONLY_MESSAGE = "该上游账号仅支持查看额度，不提供模型服务"


def quota_http_timeout() -> httpx.Timeout:
    """额度查询用的短超时：连接阶段尽快失败，避免管理页长时间 pending。"""
    seconds = get_settings().quota_timeout_seconds
    return httpx.Timeout(seconds, connect=min(5.0, seconds))


def quota_error_view(error: httpx.HTTPError) -> QuotaView:
    """把网络异常转成带可读原因的失败视图（httpx 超时异常常常没有文本）。"""
    detail = str(error).strip() or type(error).__name__
    return QuotaView(ok=False, message=f"额度查询失败：{detail}")


@dataclass
class QuotaItem:
    label: str
    type: str
    value: str | int | float


@dataclass
class QuotaView:
    ok: bool
    items: list[QuotaItem] = field(default_factory=list)
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "items": [
                {"label": item.label, "type": item.type, "value": item.value} for item in self.items
            ],
        }
        if self.message:
            payload["message"] = self.message
        return payload


class Provider:
    id: str
    label: str
    auth_type: str
    default_base_url: str
    default_models: list[str] = []
    upstream_protocol: str = "openai"
    quota_only: bool = False
    # 上游没有 Responses 桥接能力时置 True：/v1/responses 请求先落到 Chat 协议再转回去
    responses_via_chat: bool = False

    def openai_api_base(self, base_url: str) -> str:
        # 不主动补 /v1：有的上游 API 版本不是 v1（如 /v4），按用户填写的 base URL 原样使用
        return base_url.rstrip("/")

    def missing_credential(self, account: UpstreamAccount) -> bool:
        return False

    def auth_headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"} if token else {}

    def relay_headers(self, account: UpstreamAccount) -> dict[str, str]:
        if account.source != "agent":
            return {}
        return {"X-Local-Agent-Token": get_settings().local_agent_token}

    def outbound_headers(
        self,
        account: UpstreamAccount,
        token: str,
        model: str | None = None,
    ) -> dict[str, str]:
        return {
            **self.auth_headers(token or ""),
            **self.relay_headers(account),
            **spoof_headers(account.header_spoof, model=model, seed=f"account:{account.id}"),
        }

    def can_passthrough(self, inbound_protocol: str) -> bool:
        return False

    def supports_quota(self) -> bool:
        return True

    def supports_custom_quota(self) -> bool:
        return False

    def account_supports_quota(self, account: UpstreamAccount) -> bool:
        if self.supports_quota():
            return True
        if not self.supports_custom_quota():
            return False
        return (account.quota_mode or "none").strip().lower() not in {"", "none"}

    def has_quota_credential(self, account: UpstreamAccount) -> bool:
        if not self.supports_quota() and self.supports_custom_quota():
            if account.quota_token_encrypted:
                return True
            from app.providers.quota_adapters import quota_mode_uses_account_key

            if quota_mode_uses_account_key(account.quota_mode):
                return bool(get_upstream_credential(account, allow_expired=True))
            return False
        return bool(get_upstream_credential(account, allow_expired=True))

    def missing_quota_credential(self, account: UpstreamAccount) -> bool:
        if not self.supports_quota() and self.supports_custom_quota():
            return not self.has_quota_credential(account)
        return self.missing_credential(account)

    def initial_quota(self) -> QuotaView | None:
        return None

    async def complete(
        self,
        account: UpstreamAccount,
        messages: list[dict[str, Any]],
        model: str,
        stream: bool,
        extra: dict[str, Any],
        api_key: str,
    ) -> Any:
        if self.quota_only:
            raise CredentialError(QUOTA_ONLY_MESSAGE)
        settings = get_settings()
        return await litellm.acompletion(
            model=f"openai/{model}",
            messages=messages,
            api_key=api_key,
            api_base=self.openai_api_base(account.base_url),
            stream=stream,
            timeout=settings.request_timeout_seconds,
            drop_params=True,
            **extra,
            extra_headers=self.outbound_headers(account, api_key, model=model),
        )

    async def responses(
        self,
        account: UpstreamAccount,
        input_items: Any,
        model: str,
        stream: bool,
        extra: dict[str, Any],
        api_key: str,
    ) -> Any:
        if self.quota_only:
            raise CredentialError(QUOTA_ONLY_MESSAGE)
        settings = get_settings()
        return await litellm.aresponses(
            model=f"openai/{model}",
            input=input_items,
            api_key=api_key,
            api_base=self.openai_api_base(account.base_url),
            stream=stream,
            timeout=settings.request_timeout_seconds,
            drop_params=True,
            **extra,
            extra_headers=self.outbound_headers(account, api_key, model=model),
        )

    async def post_native(
        self,
        account: UpstreamAccount,
        body: dict[str, Any],
        token: str,
        inbound_headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        raise NotImplementedError

    def native_request(
        self,
        account: UpstreamAccount,
        token: str,
        inbound_headers: dict[str, str] | None = None,
    ) -> tuple[str, dict[str, str]]:
        raise NotImplementedError

    async def count_tokens_native(
        self,
        account: UpstreamAccount,
        body: dict[str, Any],
        inbound_headers: dict[str, str] | None = None,
    ) -> tuple[int, Any] | None:
        return None

    async def prepare_credential(self, account: UpstreamAccount, db: Any) -> str:
        if self.quota_only:
            raise CredentialError(QUOTA_ONLY_MESSAGE)
        if account.source == "agent":
            return "agent-managed"
        return require_upstream_credential(account)

    def model_candidate_urls(self, account: UpstreamAccount) -> list[str]:
        base = self.openai_api_base(account.base_url)
        urls = [f"{base}/models"]
        stripped = account.base_url.rstrip("/")
        for candidate in (f"{stripped}/models", f"{stripped}/v1/models"):
            if candidate not in urls:
                urls.append(candidate)
        return urls

    async def probe(self, account: UpstreamAccount) -> dict[str, Any]:
        if self.quota_only:
            return {"ok": False, "message": QUOTA_ONLY_MESSAGE}
        token = "agent-managed" if account.source == "agent" else get_upstream_credential(account)
        headers = self.outbound_headers(account, token or "")
        last_error = "未发起请求"
        started = utcnow()
        settings = get_settings()
        async with httpx.AsyncClient(timeout=settings.request_timeout_seconds) as client:
            for url in self.model_candidate_urls(account):
                try:
                    response = await client.get(url, headers=headers)
                except httpx.HTTPError as error:
                    last_error = str(error)
                    continue
                latency = int((utcnow() - started).total_seconds() * 1000)
                if response.status_code < 400:
                    account.last_probe_ok = True
                    account.last_probe_latency_ms = latency
                    account.last_probe_message = f"{response.status_code} {url}"
                    account.last_probe_at = utcnow()
                    return {
                        "ok": True,
                        "latency_ms": latency,
                        "message": account.last_probe_message,
                    }
                last_error = f"{response.status_code} {response.text[:300]}"
        latency = int((utcnow() - started).total_seconds() * 1000)
        account.last_probe_ok = False
        account.last_probe_latency_ms = latency
        account.last_probe_message = last_error
        account.last_probe_at = utcnow()
        return {"ok": False, "latency_ms": latency, "message": last_error}

    async def list_models(self, account: UpstreamAccount) -> dict[str, Any]:
        if self.quota_only:
            return {"ok": False, "models": [], "message": QUOTA_ONLY_MESSAGE}
        token = "agent-managed" if account.source == "agent" else get_upstream_credential(account, allow_expired=True)
        headers = self.outbound_headers(account, token or "")
        last_error = "未发起请求"
        settings = get_settings()
        async with httpx.AsyncClient(timeout=settings.request_timeout_seconds) as client:
            for url in self.model_candidate_urls(account):
                try:
                    response = await client.get(url, headers=headers)
                except httpx.HTTPError as error:
                    last_error = str(error)
                    continue
                if response.status_code >= 400:
                    last_error = f"{response.status_code} {response.text[:300]}"
                    continue
                try:
                    payload = response.json()
                except ValueError:
                    last_error = "上游返回的不是 JSON"
                    continue
                entries = extract_model_entries(payload)
                if entries:
                    records = enrich_model_records(
                        entries,
                        account.models_json,
                        provider=account.provider,
                        catalog=load_catalog_index(),
                    )
                    account.models_json = dump_model_records(records)
                    account.models_updated_at = utcnow()
                    return {
                        "ok": True,
                        "models": [serialize_record(record) for record in records],
                        "source": url,
                    }
                last_error = f"{url} 没有解析到模型"
        return {"ok": False, "models": [], "message": last_error}

    def store_quota(self, account: UpstreamAccount, view: QuotaView) -> dict[str, Any]:
        payload = view.to_dict()
        account.quota_json = json.dumps(payload, ensure_ascii=False)
        account.quota_updated_at = utcnow()
        return payload

    async def fetch_quota(self, account: UpstreamAccount) -> dict[str, Any]:
        if not self.supports_quota() and self.supports_custom_quota():
            mode = (account.quota_mode or "none").strip().lower()
            if not mode or mode == "none":
                return self.store_quota(account, QuotaView(ok=False, message=GENERIC_QUOTA_UNSUPPORTED))
            from app.providers.quota_adapters import load_custom_quota, quota_mode_uses_account_key

            quota_token = get_quota_credential(account)
            if not quota_token and quota_mode_uses_account_key(mode):
                quota_token = get_upstream_credential(account, allow_expired=True)
            if not quota_token:
                missing_msg = (
                    "账号尚未配置 API Key 或额度令牌"
                    if quota_mode_uses_account_key(mode)
                    else "账号尚未配置系统访问令牌"
                )
                return self.store_quota(account, QuotaView(ok=False, message=missing_msg))
            view = await load_custom_quota(
                account,
                quota_token,
                relay_headers=self.relay_headers(account),
            )
            return self.store_quota(account, view)
        token = get_upstream_credential(account, allow_expired=True)
        if not token:
            return self.store_quota(account, QuotaView(ok=False, message="账号没有可用凭证"))
        view = await self.load_quota(account, token)
        return self.store_quota(account, view)

    async def load_quota(self, account: UpstreamAccount, token: str) -> QuotaView:
        base = self.openai_api_base(account.base_url)
        headers = self.outbound_headers(account, token)
        candidates = [f"{base}/usage", f"{base}/billing"]
        async with httpx.AsyncClient(timeout=quota_http_timeout()) as client:
            for url in candidates:
                try:
                    response = await client.get(url, headers=headers)
                except httpx.HTTPError:
                    continue
                if response.status_code < 400:
                    try:
                        raw = response.json()
                        text = json.dumps(raw, ensure_ascii=False)
                    except ValueError:
                        text = response.text[:500]
                    return QuotaView(ok=True, items=[QuotaItem(label="额度", type="text", value=text)])
        return QuotaView(ok=False, message="该供应商不支持查询余额")


class OpenAICompatibleProvider(Provider):
    """OpenAI 兼容供应商标记基类。base URL 按用户填写原样使用，不自动补 /v1。"""
