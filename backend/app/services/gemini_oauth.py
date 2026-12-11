"""Google（Antigravity / Cloud Code Assist）OAuth 与内部接口封装。

协议细节参考 AIClient2API 的 `decode/antigravity/接口手册.md` 与
`src/providers/gemini/antigravity-core.js` 的实测结论：

- 只有 `Content-Type` 与 `User-Agent` 两个业务头，鉴权靠 Bearer token；
- UA 必须是 `antigravity/cli/<ver> (aidev_client; os_type=...; arch=...; cl=...; auth_method=consumer)`；
- 主通道 `v1internal:streamGenerateContent?alt=sse`，非流式对 Claude / gemini-3-pro 也要走流式再合并；
- 项目缺失时要走 `onboardUser` 长任务。

仅供自用账号接入；上游改版时优先动这里。
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, joinedload

from app.clock import utcnow
from app.config import get_settings
from app.crypto import decrypt_secret, encrypt_secret
from app.db import get_session_factory
from app.models import OAuthState, OAuthToken, UpstreamAccount

OAUTH_STATE_TTL = timedelta(minutes=20)
PROJECT_CACHE_TTL_SECONDS = 6 * 3600
REFRESH_SOON_SECONDS = 20 * 60
ONBOARD_POLL_SECONDS = 2.0
ONBOARD_MAX_POLLS = 30

PROVIDER_ID = "antigravity"

# 客户端自述，字段名按 protojson 的 camelCase；实测首轮只需要 ideType。
CLIENT_METADATA: dict[str, str] = {
    "ideType": "ANTIGRAVITY",
    "ideVersion": "1.5.18",
    "pluginVersion": "1.5.18",
    "platform": "LINUX_AMD64",
    "updateChannel": "stable",
    "ideName": "Antigravity CLI",
}

QUOTA_WINDOWS = ("5h", "weekly")
QUOTA_WINDOW_LABELS = {"5h": "5 小时额度", "weekly": "周额度"}
# 上游 bucket / group 的 displayName 是英文通用描述（如 “Five Hour Limit Remaining”），
# 透出到后台会变成截断的英文长标签，且同一窗口的多个分组看起来完全一样。
# 这类名字没有额外信息，直接丢弃，标签统一由窗口名（中文）生成。
_GENERIC_QUOTA_NAME = re.compile(r"remaining|limit|five\s*hour|5\s*hour|week", re.IGNORECASE)
_QUOTA_PRODUCT_NAME = re.compile(r"gemini|claude|gpt|openai", re.IGNORECASE)
_UUID_LIKE = re.compile(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}", re.IGNORECASE)

_project_cache: dict[int, tuple[float, str]] = {}


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def cleanup_expired_states(db: Session) -> int:
    result = db.execute(delete(OAuthState).where(OAuthState.expires_at < utcnow()))
    return result.rowcount or 0


def is_loopback_redirect(redirect_uri: str) -> bool:
    host = (urlparse(redirect_uri).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def oauth_client() -> tuple[str, str]:
    settings = get_settings()
    client_id = settings.gemini_oauth_client_id.strip()
    client_secret = settings.gemini_oauth_client_secret.strip()
    if not client_id or not client_secret:
        raise ValueError(
            "未配置 GEMINI_OAUTH_CLIENT_ID / GEMINI_OAUTH_CLIENT_SECRET，"
            "取值方式见 docs/antigravity-oauth.md"
        )
    return client_id, client_secret


def build_authorize_url(db: Session, account: UpstreamAccount) -> str:
    settings = get_settings()
    client_id, _ = oauth_client()
    cleanup_expired_states(db)
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    db.add(
        OAuthState(
            state=state,
            code_verifier=verifier,
            account_id=account.id,
            expires_at=utcnow() + OAUTH_STATE_TTL,
        )
    )
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": settings.gemini_oauth_redirect_uri,
            "scope": settings.gemini_oauth_scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            # 离线授权才能拿到 refresh token；prompt=select_account 与官方客户端一致
            "access_type": "offline",
            "prompt": "select_account",
            "include_granted_scopes": "true",
        }
    )
    return f"{settings.gemini_oauth_authorize_url}?{query}"


def parse_callback(
    callback_url: str | None = None,
    code: str | None = None,
    state: str | None = None,
) -> tuple[str, str | None]:
    """解析粘贴内容，返回 (code, state)。

    Google 回调是 loopback 地址，浏览器打不开页面，所以允许只粘 code；
    此时 state 由最近的授权记录补齐。
    """
    text = (callback_url or "").strip()
    parsed_code = (code or "").strip() or None
    parsed_state = (state or "").strip() or None
    if text:
        if text.startswith("http://") or text.startswith("https://"):
            query = parse_qs(urlparse(text).query)
            error = (query.get("error") or [None])[0]
            if error:
                raise ValueError(f"授权被拒绝：{error}")
            parsed_code = (query.get("code") or [None])[0] or parsed_code
            parsed_state = (query.get("state") or [None])[0] or parsed_state
        elif not parsed_code:
            parsed_code = text
    if not parsed_code:
        raise ValueError("请粘贴授权后浏览器地址栏里的完整回调链接（含 code 参数）")
    return parsed_code, parsed_state


def latest_state(db: Session, account_id: int) -> OAuthState | None:
    return db.scalar(
        select(OAuthState)
        .where(OAuthState.account_id == account_id, OAuthState.expires_at > utcnow())
        .order_by(OAuthState.id.desc())
    )


async def complete_oauth_from_paste(
    db: Session,
    *,
    account_id: int,
    pasted: str,
    code: str | None = None,
    state: str | None = None,
) -> UpstreamAccount:
    account = db.get(UpstreamAccount, account_id)
    if account is None:
        raise ValueError("授权对应的账号不存在")
    parsed_code, parsed_state = parse_callback(pasted, code, state)
    if parsed_state is None:
        record = latest_state(db, account_id)
        if record is None:
            raise ValueError("没有进行中的授权，请重新点「去授权」")
    else:
        record = db.scalar(select(OAuthState).where(OAuthState.state == parsed_state))
        if record is None or record.expires_at < utcnow():
            raise ValueError("授权状态无效或已过期，请重新点「去授权」")
        if record.account_id != account_id:
            raise ValueError("回调链接不属于当前账号")
    return await exchange_code(db, parsed_code, record.state)


async def exchange_code(db: Session, code: str, state: str) -> UpstreamAccount:
    settings = get_settings()
    client_id, client_secret = oauth_client()
    record = db.scalar(select(OAuthState).where(OAuthState.state == state))
    if record is None or record.expires_at < utcnow():
        raise ValueError("授权状态无效或已过期")
    account = db.get(UpstreamAccount, record.account_id)
    if account is None:
        raise ValueError("授权对应的账号不存在")
    async with httpx.AsyncClient(timeout=settings.request_timeout_seconds) as client:
        response = await client.post(
            settings.gemini_oauth_token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": settings.gemini_oauth_redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": record.code_verifier,
            },
            headers={"Accept": "application/json"},
        )
    db.delete(record)
    if response.status_code >= 400:
        raise ValueError(f"兑换 Google token 失败: {response.status_code} {response.text[:300]}")
    _store_tokens(db, account, response.json())
    _project_cache.pop(account.id, None)
    return account


def _store_tokens(db: Session, account: UpstreamAccount, payload: dict[str, Any]) -> None:
    settings = get_settings()
    access = payload.get("access_token")
    if not access:
        raise ValueError("Google 未返回 access_token")
    expires_in = int(payload.get("expires_in") or 3600)
    refresh = payload.get("refresh_token")
    if account.oauth_token is None:
        account.oauth_token = OAuthToken(account_id=account.id, access_token_encrypted="")
        db.add(account.oauth_token)
    account.oauth_token.access_token_encrypted = encrypt_secret(access, settings.app_secret_key)
    if refresh:
        account.oauth_token.refresh_token_encrypted = encrypt_secret(refresh, settings.app_secret_key)
    account.oauth_token.expires_at = utcnow() + timedelta(seconds=max(60, expires_in - 60))
    account.oauth_token.scope = payload.get("scope")
    account.oauth_token.updated_at = utcnow()


async def refresh_oauth_token(db: Session, account: UpstreamAccount) -> str:
    settings = get_settings()
    client_id, client_secret = oauth_client()
    token = account.oauth_token
    if token is None or not token.refresh_token_encrypted:
        raise ValueError("Google 授权已过期，请重新授权")
    refresh_token = decrypt_secret(token.refresh_token_encrypted, settings.app_secret_key)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout_seconds, connect=min(5.0, settings.request_timeout_seconds))
    ) as client:
        response = await client.post(
            settings.gemini_oauth_token_url,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
            headers={"Accept": "application/json"},
        )
    if response.status_code >= 400:
        raise ValueError("Google token 刷新失败，请重新授权")
    _store_tokens(db, account, response.json())
    db.flush()
    return decrypt_secret(account.oauth_token.access_token_encrypted, settings.app_secret_key)  # type: ignore[union-attr]


async def refresh_if_needed(db: Session, account: UpstreamAccount) -> str:
    settings = get_settings()
    token = account.oauth_token
    if token is None:
        raise ValueError("Google 账号尚未授权")
    if token.expires_at is None or token.expires_at > utcnow() + timedelta(seconds=60):
        return decrypt_secret(token.access_token_encrypted, settings.app_secret_key)
    return await refresh_oauth_token(db, account)


def accounts_due_for_refresh(db: Session, *, soon_seconds: int = REFRESH_SOON_SECONDS) -> list[UpstreamAccount]:
    cutoff = utcnow() + timedelta(seconds=soon_seconds)
    rows = db.scalars(
        select(UpstreamAccount)
        .options(joinedload(UpstreamAccount.oauth_token))
        .where(UpstreamAccount.status == "active", UpstreamAccount.provider == PROVIDER_ID)
    ).all()
    due: list[UpstreamAccount] = []
    for account in rows:
        token = account.oauth_token
        if token is None or not token.refresh_token_encrypted:
            continue
        if token.expires_at is not None and token.expires_at <= cutoff:
            due.append(account)
    return due


async def refresh_expiring_tokens() -> int:
    session = get_session_factory()()
    try:
        account_ids = [account.id for account in accounts_due_for_refresh(session)]
    finally:
        session.close()
    refreshed = 0
    for account_id in account_ids:
        session = get_session_factory()()
        try:
            account = session.scalar(
                select(UpstreamAccount)
                .options(joinedload(UpstreamAccount.oauth_token))
                .where(UpstreamAccount.id == account_id)
            )
            if account is None:
                continue
            await refresh_oauth_token(session, account)
            session.commit()
            refreshed += 1
        except Exception:
            session.rollback()
        finally:
            session.close()
    return refreshed


# ---- Cloud Code Assist 调用 ----


def cli_headers(token: str) -> dict[str, str]:
    settings = get_settings()
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": settings.antigravity_user_agent,
    }


def endpoint(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}{path}"


def candidate_bases(account: UpstreamAccount) -> list[str]:
    """账号填了 base_url 就以它为主端点，失败后仍按 daily → prod 的默认链降级。

    账号的 base_url 由创建时的默认值写入，默认顺序调整后由 db.py 的数据迁移同步，
    这里保持「有值即主端点」的语义，不做猜测。
    """
    settings = get_settings()
    primary = (account.base_url or "").strip() or settings.antigravity_base_url
    bases = [primary.rstrip("/")]
    for fallback in settings.antigravity_fallback_base_urls.split(","):
        fallback = fallback.strip().rstrip("/")
        if fallback and fallback not in bases:
            bases.append(fallback)
    return bases


def _metadata() -> dict[str, str]:
    return dict(CLIENT_METADATA)


async def load_code_assist(token: str, base_url: str, *, client: httpx.AsyncClient) -> dict[str, Any]:
    bodies = [
        {"metadata": _metadata(), "mode": "FULL_ELIGIBILITY_CHECK"},
        {"metadata": {"ideType": "ANTIGRAVITY"}},
        {"metadata": {"pluginType": "GEMINI"}},
    ]
    last_error = "未发起请求"
    for body in bodies:
        response = await client.post(
            endpoint(base_url, "/v1internal:loadCodeAssist"),
            headers=cli_headers(token),
            json=body,
        )
        if response.status_code < 400:
            payload = response.json()
            return payload if isinstance(payload, dict) else {}
        last_error = f"{response.status_code} {response.text[:300]}"
        if response.status_code not in (400, 404):
            break
    raise ValueError(f"loadCodeAssist 失败：{last_error}")


def parse_project(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for source in (payload, payload.get("response") if isinstance(payload.get("response"), dict) else {}):
        if not isinstance(source, dict):
            continue
        value = source.get("cloudaicompanionProject") or source.get("cloudaicompanion_project")
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            nested = value.get("id") or value.get("name") or value.get("projectNumber")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return None


def parse_tier(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    paid = payload.get("paidTier") if isinstance(payload.get("paidTier"), dict) else {}
    current = payload.get("currentTier") if isinstance(payload.get("currentTier"), dict) else {}
    for tier in (paid, current):
        name = tier.get("name") or tier.get("id")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def default_tier_id(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    allowed = payload.get("allowedTiers")
    if isinstance(allowed, list):
        for tier in allowed:
            if isinstance(tier, dict) and tier.get("isDefault") and tier.get("id"):
                return str(tier["id"])
        for tier in allowed:
            if isinstance(tier, dict) and tier.get("id"):
                return str(tier["id"])
    current = payload.get("currentTier")
    if isinstance(current, dict) and current.get("id"):
        return str(current["id"])
    return None


async def onboard_user(token: str, base_url: str, tier_id: str, *, client: httpx.AsyncClient) -> str | None:
    """没有项目时走开通长任务；成功返回项目 id。"""
    body = {"tierId": tier_id, "metadata": _metadata()}
    payload: dict[str, Any] = {}
    for _ in range(ONBOARD_MAX_POLLS):
        response = await client.post(
            endpoint(base_url, "/v1internal:onboardUser"),
            headers=cli_headers(token),
            json=body,
        )
        if response.status_code >= 400:
            raise ValueError(f"onboardUser 失败：{response.status_code} {response.text[:300]}")
        payload = response.json() if response.text else {}
        if not isinstance(payload, dict):
            payload = {}
        if payload.get("error"):
            raise ValueError(f"onboardUser 返回错误：{payload['error']}")
        if payload.get("done"):
            return parse_project(payload)
        await _sleep(ONBOARD_POLL_SECONDS)
    raise ValueError("onboardUser 超时，请稍后在后台重试「探测」")


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


def cached_project(account_id: int) -> str | None:
    entry = _project_cache.get(account_id)
    if entry is None:
        return None
    expires_at, project = entry
    if expires_at <= time.monotonic():
        _project_cache.pop(account_id, None)
        return None
    return project


def remember_project(account_id: int, project: str) -> None:
    _project_cache[account_id] = (time.monotonic() + PROJECT_CACHE_TTL_SECONDS, project)


def forget_project(account_id: int) -> None:
    _project_cache.pop(account_id, None)


async def resolve_project(
    account: UpstreamAccount,
    token: str,
    base_url: str,
    *,
    allow_onboard: bool = False,
) -> str | None:
    """取项目 id：缓存 → loadCodeAssist → 可选 onboardUser。"""
    cached = cached_project(account.id)
    if cached:
        return cached
    timeout = httpx.Timeout(get_settings().quota_timeout_seconds, connect=min(5.0, get_settings().quota_timeout_seconds))
    async with httpx.AsyncClient(timeout=timeout) as client:
        payload = await load_code_assist(token, base_url, client=client)
        project = parse_project(payload)
        if project:
            remember_project(account.id, project)
            return project
        if not allow_onboard:
            return None
        tier_id = default_tier_id(payload)
        if not tier_id:
            raise ValueError("loadCodeAssist 没有返回可开通档位，账号可能不满足条件")
        project = await onboard_user(token, base_url, tier_id, client=client)
    if project:
        remember_project(account.id, project)
    return project


async def fetch_available_models(token: str, project: str | None, base_url: str) -> dict[str, Any]:
    timeout = get_settings().quota_timeout_seconds
    body: dict[str, Any] = {}
    if project:
        body["project"] = project
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=min(5.0, timeout))) as client:
        response = await client.post(
            endpoint(base_url, "/v1internal:fetchAvailableModels"),
            headers=cli_headers(token),
            json=body,
        )
    if response.status_code >= 400:
        raise ValueError(f"fetchAvailableModels 失败：{response.status_code} {response.text[:300]}")
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


async def fetch_quota_summary(token: str, project: str, base_url: str) -> dict[str, Any]:
    timeout = get_settings().quota_timeout_seconds
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=min(5.0, timeout))) as client:
        response = await client.post(
            endpoint(base_url, "/v1internal:retrieveUserQuotaSummary"),
            headers=cli_headers(token),
            json={"project": project},
        )
    if response.status_code >= 400:
        raise ValueError(f"retrieveUserQuotaSummary 失败：{response.status_code} {response.text[:300]}")
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


def parse_available_models(payload: Any) -> list[dict[str, Any]]:
    """把 fetchAvailableModels 的响应整理成 [{id, entry}]，兼容对象/数组两种形态。"""
    raw: Any = payload.get("models") if isinstance(payload, dict) else None
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, list):
        pairs = [
            (str(item.get("id") or item.get("name") or ""), item)
            for item in raw
            if isinstance(item, dict)
        ]
    else:
        return []
    entries: list[dict[str, Any]] = []
    for model_id, meta in pairs:
        model_id = str(model_id or "").strip()
        if model_id.startswith("models/"):
            model_id = model_id[len("models/") :]
        # 上游模型表里混着 chat_*/tab_* 之类的内部条目，只保留公开模型
        if not model_id or not re.match(r"^(gemini-|claude-|gpt-)", model_id, re.IGNORECASE):
            continue
        info = meta if isinstance(meta, dict) else {}
        if info.get("disabled"):
            continue
        entry: dict[str, Any] = {"id": model_id}
        context = info.get("maxTokens") or info.get("max_tokens")
        output = info.get("maxOutputTokens") or info.get("max_output_tokens")
        if isinstance(context, int | float):
            entry["context_window"] = int(context)
        if isinstance(output, int | float):
            entry["max_output_tokens"] = int(output)
        if info.get("supportsImages") or info.get("supports_images"):
            entry["modalities"] = {"input": ["text", "image"], "output": ["text"]}
        if info.get("displayName") or info.get("display_name"):
            entry["display_name"] = str(info.get("displayName") or info.get("display_name"))
        if info.get("supportsThinking") or info.get("supports_thinking"):
            entry["reasoning"] = True
        entries.append({"id": model_id, "entry": entry})
    entries.sort(key=lambda item: item["id"])
    return entries


def parse_quota_windows(payload: Any) -> list[dict[str, Any]]:
    """解析 retrieveUserQuotaSummary 的分组窗口（5h / weekly）。

    响应可能是 {groups:[{buckets:[]}]}、{buckets:[]}，或嵌在 quotaSummary 下；
    remainingFraction 与 remainingAmount 互斥，后者不折算百分比。

    同一窗口可能出现多个分组（例如 Gemini / Claude 各自一份 5h、周额度）。
    这类重复窗口用分组名做后缀区分，避免后台出现同名卡片互相覆盖。
    """
    windows: dict[str, dict[str, Any]] = {}
    seen: set[int] = set()
    summary = payload
    while isinstance(summary, dict) and id(summary) not in seen:
        seen.add(id(summary))
        groups = summary.get("groups")
        if isinstance(groups, list):
            for group in groups:
                if not isinstance(group, dict) or group.get("disabled"):
                    continue
                buckets = group.get("buckets")
                if not isinstance(buckets, list):
                    continue
                for bucket in buckets:
                    _collect_bucket(windows, bucket, group)
        buckets = summary.get("buckets")
        if isinstance(buckets, list):
            for bucket in buckets:
                _collect_bucket(windows, bucket, None)
        summary = summary.get("quotaSummary") or summary.get("quota_summary")
    items = list(windows.values())
    counts: dict[str, int] = {}
    for item in items:
        counts[item["window"]] = counts.get(item["window"], 0) + 1
    merged: dict[str, dict[str, Any]] = {}
    for item in items:
        if counts[item["window"]] > 1:
            suffix = _quota_group_suffix(item)
            if suffix:
                item["label"] = f"{item['label']} · {suffix}"
        current = merged.get(item["label"])
        # 同名窗口无法分开展示时保留剩余最少的那个，至少不会高估可用额度。
        if current is None or item["fraction"] < current["fraction"]:
            merged[item["label"]] = item
    order = {name: index for index, name in enumerate(QUOTA_WINDOWS)}
    return sorted(merged.values(), key=lambda item: (order.get(item["window"], 99), item["label"]))


def _collect_bucket(windows: dict[str, dict[str, Any]], bucket: Any, group: Any) -> None:
    if not isinstance(bucket, dict) or bucket.get("disabled"):
        return
    window = bucket.get("window") or bucket.get("windowType")
    if window not in QUOTA_WINDOWS:
        return
    fraction = bucket.get("remainingFraction")
    if fraction is None:
        fraction = bucket.get("remaining_fraction")
    if fraction is None and isinstance(bucket.get("remaining"), dict):
        fraction = bucket["remaining"].get("remainingFraction")
    if not isinstance(fraction, int | float) or not 0 <= float(fraction) <= 1:
        return
    group_name = ""
    group_id = ""
    if isinstance(group, dict):
        group_name = str(group.get("displayName") or group.get("display_name") or "")
        group_id = str(group.get("groupId") or group.get("group_id") or "")
    bucket_name = str(bucket.get("displayName") or bucket.get("display_name") or "")
    bucket_id = str(bucket.get("bucketId") or bucket.get("bucket_id") or "")
    label = QUOTA_WINDOW_LABELS.get(window, "额度")
    reset = bucket.get("resetTime") or bucket.get("reset_time")
    key = f"{window}:{bucket_id or group_id or group_name or bucket_name}"
    current = windows.get(key)
    value = float(fraction)
    if current is not None and current["fraction"] <= value:
        return
    windows[key] = {
        "window": window,
        "label": label,
        "fraction": value,
        "reset": reset if isinstance(reset, str) else None,
        "group": group_name,
        "group_id": group_id,
        "bucket": bucket_name,
        "bucket_id": bucket_id,
    }


_PRODUCT_LABELS = (("gemini", "Gemini"), ("claude", "Claude"), ("openai", "OpenAI"), ("gpt", "GPT"))


def _product_label(name: str) -> str:
    """把上游的英文分组名收敛成短产品名，例如 Claude and GPT models → Claude / GPT。"""
    lowered = name.lower()
    labels: list[str] = []
    for token, label in _PRODUCT_LABELS:
        if token in lowered and label not in labels:
            labels.append(label)
    return " / ".join(labels)


def _quota_group_suffix(item: dict[str, Any]) -> str:
    """重复窗口的区分后缀：优先分组/产品名，其次从 bucketId 里认产品线。"""
    for raw in (item.get("group"), item.get("bucket")):
        name = str(raw or "").strip()
        if not name:
            continue
        product = _product_label(name)
        if product:
            return product
        if not _looks_generic_quota_name(name):
            return name
    bucket_id = str(item.get("bucket_id") or "")
    lowered = bucket_id.lower()
    if "gemini" in lowered:
        return "Gemini"
    if "claude" in lowered:
        return "Claude"
    # 机器生成的桶 id（uuid / 长哈希）拿去当标签只会更难看，宁可不加后缀。
    if _UUID_LIKE.fullmatch(bucket_id) or len(bucket_id) > 24:
        return ""
    return bucket_id


def _looks_generic_quota_name(name: str) -> bool:
    if _QUOTA_PRODUCT_NAME.search(name):
        return False
    return bool(_GENERIC_QUOTA_NAME.search(name))


def parse_model_quota(payload: Any) -> tuple[float | None, str | None]:
    """fetchAvailableModels 里每个模型自带的 quotaInfo，作为摘要接口的兜底。"""
    raw: Any = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        return None, None
    fractions: list[float] = []
    resets: list[str] = []
    for meta in raw.values():
        if not isinstance(meta, dict):
            continue
        quota = meta.get("quotaInfo") or meta.get("quota_info") or {}
        if not isinstance(quota, dict) or quota.get("disabled"):
            continue
        fraction = quota.get("remainingFraction")
        if isinstance(fraction, int | float):
            fractions.append(float(fraction))
        reset = quota.get("resetTime")
        if isinstance(reset, str) and reset:
            resets.append(reset)
    return (min(fractions) if fractions else None, min(resets) if resets else None)


def upstream_error(payload: Any) -> tuple[int, str, str | None]:
    """从 google.rpc.Status 错误体里取出 (http 状态, 可读信息, 额度恢复时间)。"""
    body = payload if isinstance(payload, dict) else {}
    error = body.get("error")
    if not isinstance(error, dict):
        inner = body.get("response")
        error = inner.get("error") if isinstance(inner, dict) else None
    if not isinstance(error, dict):
        return 502, "上游返回了无法识别的错误结构", None
    status = error.get("code")
    http_status = int(status) if isinstance(status, int) and 400 <= status <= 599 else 502
    message = str(error.get("message") or error.get("status") or "上游返回错误")
    details = error.get("details")
    reset_at: str | None = None
    if isinstance(details, list):
        for detail in details:
            if not isinstance(detail, dict):
                continue
            metadata = detail.get("metadata")
            if isinstance(metadata, dict):
                stamp = metadata.get("quotaResetTimeStamp") or metadata.get("quotaResetTime")
                if isinstance(stamp, str) and stamp:
                    reset_at = stamp
                delay = metadata.get("quotaResetDelay")
                if not reset_at and isinstance(delay, str) and delay:
                    reset_at = f"{delay} 后"
            reason = detail.get("reason")
            if isinstance(reason, str) and reason and reason not in message:
                message = f"{message}（{reason}）"
    return http_status, message, reset_at


def is_tos_violation(payload: Any) -> bool:
    body = payload if isinstance(payload, dict) else {}
    error = body.get("error")
    if not isinstance(error, dict):
        return False
    if error.get("reason") == "TOS_VIOLATION" or error.get("status") == "TOS_VIOLATION":
        return True
    details = error.get("details")
    if isinstance(details, list):
        return any(isinstance(detail, dict) and detail.get("reason") == "TOS_VIOLATION" for detail in details)
    return False


def prompt_block_reason(payload: Any) -> str | None:
    body = payload.get("response") if isinstance(payload, dict) and isinstance(payload.get("response"), dict) else payload
    if not isinstance(body, dict):
        return None
    feedback = body.get("promptFeedback")
    if not isinstance(feedback, dict):
        return None
    reason = feedback.get("blockReason")
    if isinstance(reason, str) and reason and reason != "BLOCK_REASON_UNSPECIFIED":
        return str(feedback.get("blockReasonMessage") or reason)
    return None
