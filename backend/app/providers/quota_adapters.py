from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from app.models import UpstreamAccount
from app.providers.base import QuotaItem, QuotaView, quota_error_view, quota_http_timeout

QUOTA_MODE_NONE = "none"
QUOTA_MODE_NEW_API = "new_api"
QUOTA_MODE_RIGHT_CODE = "right_code"

# 通用供应商可选的额度查询模式（后续接入其他中转协议只需在此登记适配器）
CUSTOM_QUOTA_MODES: tuple[tuple[str, str], ...] = (
    (QUOTA_MODE_NEW_API, "New API / One API"),
    (QUOTA_MODE_RIGHT_CODE, "Right Code / RightAPI"),
)
ALLOWED_QUOTA_MODES = frozenset({QUOTA_MODE_NONE, *(mode_id for mode_id, _ in CUSTOM_QUOTA_MODES)})

DEFAULT_NEW_API_QUOTA_PER_UNIT = 500_000.0


def quota_mode_uses_account_key(mode: str | None) -> bool:
    """该额度协议是否允许默认复用账号自身的 API Key。"""
    return (mode or "").strip().lower() == QUOTA_MODE_RIGHT_CODE


def normalize_quota_mode(value: str | None) -> str:
    cleaned = (value or "").strip().lower()
    if not cleaned:
        return QUOTA_MODE_NONE
    if cleaned not in ALLOWED_QUOTA_MODES:
        raise ValueError(f"不支持的额度模式：{value}")
    return cleaned


def optional_quota_mode(value: str | None) -> str | None:
    if value is None:
        return None
    return normalize_quota_mode(value)


def normalize_quota_user_id(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if len(cleaned) > 64:
        raise ValueError("用户 ID 最长 64 位")
    return cleaned


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def new_api_origin(base_url: str, quota_base_url: str | None = None) -> str:
    """解析站点根地址。

    优先使用单独填写的额度站点地址（允许带子路径，自动去掉末尾 /v1 或 /draw）；
    留空时从账号 base_url 提取 scheme://netloc。
    """
    explicit = (quota_base_url or "").strip().rstrip("/")
    if explicit:
        lower = explicit.lower()
        for suffix in ("/v1", "/draw"):
            if lower.endswith(suffix):
                explicit = explicit[: -len(suffix)].rstrip("/")
                break
        return explicit
    parts = urlsplit((base_url or "").strip())
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return ""


def parse_new_api_status(raw: Any) -> dict[str, Any]:
    """解析 /api/status 中的货币与单位换算配置，缺省或异常时回退到 New API 默认值。"""
    config: dict[str, Any] = {
        "quota_per_unit": DEFAULT_NEW_API_QUOTA_PER_UNIT,
        "display_in_currency": True,
        "quota_display_type": "USD",
        "usd_exchange_rate": 1.0,
        "custom_currency_symbol": "¤",
        "custom_currency_exchange_rate": 1.0,
    }
    if not isinstance(raw, dict):
        return config
    data = raw.get("data")
    if not isinstance(data, dict):
        return config

    per_unit = _as_number(data.get("quota_per_unit"))
    if per_unit is not None and per_unit > 0:
        config["quota_per_unit"] = per_unit

    if isinstance(data.get("display_in_currency"), bool):
        config["display_in_currency"] = data["display_in_currency"]

    display_type = str(data.get("quota_display_type") or "").strip().upper()
    if display_type in {"USD", "CNY", "TOKENS", "CUSTOM"}:
        config["quota_display_type"] = display_type

    usd_rate = _as_number(data.get("usd_exchange_rate"))
    if usd_rate is not None and usd_rate > 0:
        config["usd_exchange_rate"] = usd_rate

    custom_symbol = str(data.get("custom_currency_symbol") or "").strip()
    if custom_symbol:
        config["custom_currency_symbol"] = custom_symbol

    custom_rate = _as_number(data.get("custom_currency_exchange_rate"))
    if custom_rate is not None and custom_rate > 0:
        config["custom_currency_exchange_rate"] = custom_rate

    return config


def format_new_api_quota(raw_quota: float, status_cfg: dict[str, Any]) -> tuple[str, str]:
    """按站点展示策略把 New API 内部整数额度换算成可读金额或 token 数。"""
    display_type = str(status_cfg.get("quota_display_type") or "USD").upper()
    if not status_cfg.get("display_in_currency", True) or display_type == "TOKENS":
        return "剩余额度", f"{int(round(raw_quota)):,} tokens"

    unit = float(status_cfg.get("quota_per_unit") or DEFAULT_NEW_API_QUOTA_PER_UNIT)
    if unit <= 0:
        unit = DEFAULT_NEW_API_QUOTA_PER_UNIT

    if display_type == "CNY":
        rate = float(status_cfg.get("usd_exchange_rate") or 1.0)
        amount = raw_quota / unit * rate
        return "CNY", f"¥{amount:.2f}"
    if display_type == "CUSTOM":
        rate = float(status_cfg.get("custom_currency_exchange_rate") or 1.0)
        symbol = str(status_cfg.get("custom_currency_symbol") or "¤")
        amount = raw_quota / unit * rate
        return "余额", f"{symbol}{amount:.2f}"

    amount = raw_quota / unit
    return "USD", f"${amount:.2f}"


def new_api_quota_items(user_data: dict[str, Any], status_cfg: dict[str, Any]) -> list[QuotaItem]:
    """把 /api/user/self 的 data 转成统一的 QuotaItem 列表。"""
    remain_raw = _as_number(user_data.get("quota"))
    if remain_raw is None:
        return []

    label, remain_text = format_new_api_quota(remain_raw, status_cfg)
    items: list[QuotaItem] = [QuotaItem(label=label, type="text", value=remain_text)]

    used_raw = _as_number(user_data.get("used_quota"))
    if used_raw is not None:
        _, used_text = format_new_api_quota(used_raw, status_cfg)
        items.append(QuotaItem(label="已用额度", type="text", value=used_text))

    request_count = _as_number(user_data.get("request_count"))
    if request_count is not None:
        items.append(QuotaItem(label="请求次数", type="text", value=f"{int(round(request_count)):,}"))

    group = user_data.get("group")
    if isinstance(group, str) and group.strip():
        items.append(QuotaItem(label="分组", type="text", value=group.strip()))

    status = user_data.get("status")
    if status is not None and status != 1:
        items.append(QuotaItem(label="状态", type="text", value="账号已被禁用"))
    elif remain_raw <= 0:
        items.append(QuotaItem(label="状态", type="text", value="余额不足，可能无法继续调用"))

    return items


def _strip_bearer(token: str) -> str:
    cleaned = token.strip()
    if cleaned.lower().startswith("bearer "):
        return cleaned[7:].strip()
    return cleaned


def _extract_error_message(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()[:300]
        error = payload.get("error")
        if isinstance(error, dict):
            nested = error.get("message")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()[:300]
    return None


async def load_new_api_quota(
    account: UpstreamAccount,
    token: str,
    *,
    relay_headers: dict[str, str] | None = None,
) -> QuotaView:
    origin = new_api_origin(account.base_url, account.quota_base_url)
    if not origin:
        return QuotaView(ok=False, message="无法从账号地址解析站点根地址，请检查 Base URL 或填写额度站点地址")

    cleaned_token = _strip_bearer(token)
    if not cleaned_token:
        return QuotaView(ok=False, message="尚未配置系统访问令牌")

    extra_relay = dict(relay_headers or {})
    status_headers = {**extra_relay, "Accept": "application/json"}
    auth_headers = {
        **extra_relay,
        "Authorization": f"Bearer {cleaned_token}",
        "Accept": "application/json",
    }
    user_id = (account.quota_user_id or "").strip()
    if user_id:
        auth_headers["New-Api-User"] = user_id

    async with httpx.AsyncClient(timeout=quota_http_timeout(), follow_redirects=True) as client:
        status_cfg = parse_new_api_status(None)
        try:
            status_resp = await client.get(f"{origin}/api/status", headers=status_headers)
            if status_resp.status_code < 400:
                status_cfg = parse_new_api_status(status_resp.json())
        except (httpx.HTTPError, ValueError):
            pass

        try:
            response = await client.get(f"{origin}/api/user/self", headers=auth_headers)
        except httpx.HTTPError as error:
            return quota_error_view(error)

    if response.status_code in (401, 403):
        detail = _extract_error_message(response)
        return QuotaView(ok=False, message=detail or "系统访问令牌无效或无权查询额度")
    if response.status_code >= 400:
        detail = _extract_error_message(response)
        return QuotaView(ok=False, message=detail or f"{response.status_code} {response.text[:300]}")

    try:
        raw = response.json()
    except ValueError:
        return QuotaView(ok=False, message="上游返回的不是 JSON")
    if not isinstance(raw, dict):
        return QuotaView(ok=False, message="额度格式无法识别")
    if raw.get("success") is False:
        reason = raw.get("message") or "上游拒绝了额度查询"
        return QuotaView(ok=False, message=str(reason)[:300])

    user_data = raw.get("data")
    if not isinstance(user_data, dict):
        return QuotaView(ok=False, message="上游未返回用户信息")

    items = new_api_quota_items(user_data, status_cfg)
    if not items:
        return QuotaView(ok=False, message="没有解析到额度信息")
    return QuotaView(ok=True, items=items)


def _right_code_subscription_items(entry: dict[str, Any], index: int) -> list[QuotaItem]:
    total = _as_number(entry.get("total_quota"))
    used = _as_number(entry.get("used_quota"))
    remaining = _as_number(entry.get("remaining_quota"))
    if used is None and total is not None and remaining is not None:
        used = max(0.0, total - remaining)
    if remaining is None and total is not None and used is not None:
        remaining = max(0.0, total - used)

    name = str(entry.get("name") or "").strip() or (f"套餐 {index + 1}" if index > 0 else "套餐额度")
    items: list[QuotaItem] = []
    if total is not None and total > 0 and used is not None:
        percent = round(min(max(used / total * 100, 0.0), 100.0), 1)
        items.append(QuotaItem(label=name, type="progress", value=percent))
        details = [f"${used:.2f} / ${total:.2f}"]
        expired_at = str(entry.get("expired_at") or "").strip()
        if expired_at:
            details.append(f"到期：{expired_at}")
        reset_today = entry.get("reset_today")
        if isinstance(reset_today, bool):
            details.append("今日已重置" if reset_today else "今日未重置")
        items.append(QuotaItem(label=name, type="text", value=" · ".join(details)))
    elif remaining is not None:
        items.append(QuotaItem(label=name, type="text", value=f"剩余 ${remaining:.2f}"))
    return items


def right_code_quota_items(raw: dict[str, Any]) -> list[QuotaItem]:
    """解析 Right Code / RightAPI `/account/summary` 返回的余额与套餐信息。"""
    items: list[QuotaItem] = []
    balance = _as_number(raw.get("balance"))
    if balance is not None:
        items.append(QuotaItem(label="USD", type="text", value=f"${balance:.2f}"))

    raw_subs = raw.get("subscriptions")
    sub_summary = raw.get("subscription") if isinstance(raw.get("subscription"), dict) else None
    has_sub_items = False
    if isinstance(raw_subs, list) and raw_subs:
        for index, sub in enumerate(raw_subs):
            if not isinstance(sub, dict):
                continue
            merged = dict(sub)
            if index == 0 and sub_summary:
                for field in ("total_quota", "used_quota", "remaining_quota"):
                    if merged.get(field) is None and sub_summary.get(field) is not None:
                        merged[field] = sub_summary[field]
            sub_items = _right_code_subscription_items(merged, index)
            if sub_items:
                has_sub_items = True
                items.extend(sub_items)
    elif sub_summary:
        sub_items = _right_code_subscription_items(sub_summary, 0)
        if sub_items:
            has_sub_items = True
            items.extend(sub_items)

    if balance is not None and balance <= 0 and not has_sub_items:
        items.append(QuotaItem(label="状态", type="text", value="余额不足，可能无法继续调用"))
    return items


async def load_right_code_quota(
    account: UpstreamAccount,
    token: str,
    *,
    relay_headers: dict[str, str] | None = None,
) -> QuotaView:
    origin = new_api_origin(account.base_url, account.quota_base_url)
    if not origin:
        return QuotaView(ok=False, message="无法从账号地址解析站点根地址，请检查 Base URL 或填写额度站点地址")

    cleaned_token = _strip_bearer(token)
    if not cleaned_token:
        return QuotaView(ok=False, message="账号尚未配置 API Key 或额度令牌")

    headers = {
        **dict(relay_headers or {}),
        "Authorization": f"Bearer {cleaned_token}",
        "Accept": "application/json",
    }
    async with httpx.AsyncClient(timeout=quota_http_timeout(), follow_redirects=True) as client:
        try:
            response = await client.get(f"{origin}/account/summary", headers=headers)
        except httpx.HTTPError as error:
            return quota_error_view(error)

    if response.status_code in (401, 403):
        detail = _extract_error_message(response)
        return QuotaView(ok=False, message=detail or "API Key 无效或无权查询额度")
    if response.status_code >= 400:
        detail = _extract_error_message(response)
        return QuotaView(ok=False, message=detail or f"{response.status_code} {response.text[:300]}")

    try:
        raw = response.json()
    except ValueError:
        return QuotaView(ok=False, message="上游返回的不是 JSON")
    if not isinstance(raw, dict):
        return QuotaView(ok=False, message="额度格式无法识别")

    items = right_code_quota_items(raw)
    if not items:
        return QuotaView(ok=False, message="没有解析到额度信息")
    return QuotaView(ok=True, items=items)


async def load_custom_quota(
    account: UpstreamAccount,
    token: str,
    *,
    relay_headers: dict[str, str] | None = None,
) -> QuotaView:
    mode = normalize_quota_mode(account.quota_mode)
    if mode == QUOTA_MODE_NEW_API:
        return await load_new_api_quota(account, token, relay_headers=relay_headers)
    if mode == QUOTA_MODE_RIGHT_CODE:
        return await load_right_code_quota(account, token, relay_headers=relay_headers)
    return QuotaView(ok=False, message="当前账号未开启额度查询")
