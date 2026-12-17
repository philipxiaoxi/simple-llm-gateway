"""本机 Antigravity 用量上报的校验、幂等写入与统计刷新。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.clock import to_shanghai, utcnow
from app.crypto import hash_api_key
from app.models import RequestLog, UpstreamAccount, UsageIngestSource
from app.services import dashboard_stats

PROTOCOL = "antigravity"
CLIENT_NAME = "Antigravity"
MAX_ROWS_PER_BATCH = 2000
MAX_VALUE = 1_000_000_000
MAX_FUTURE_SKEW_MINUTES = 10


class UsageIngestAuthError(Exception):
    """令牌校验失败：status_code 区分 401 与 403。"""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _clip(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:limit]


def check_token(db: Session, raw_token: str | None) -> tuple[UsageIngestSource, UpstreamAccount]:
    """校验采集令牌并返回绑定的账号；失败时抛出携带状态码的异常。"""
    token = (raw_token or "").strip()
    if not token or not token.startswith("agy-"):
        raise UsageIngestAuthError(401, "采集令牌缺失或无效")
    source = db.scalar(
        select(UsageIngestSource).where(UsageIngestSource.token_hash == hash_api_key(token))
    )
    if source is None:
        raise UsageIngestAuthError(401, "采集令牌缺失或无效")
    if not bool(source.enabled):
        raise UsageIngestAuthError(401, "采集令牌已停用")
    account = db.get(UpstreamAccount, source.account_id)
    if account is None:
        raise UsageIngestAuthError(403, "绑定的上游账号已删除")
    if account.provider != PROTOCOL:
        raise UsageIngestAuthError(403, "绑定账号不是 Antigravity 账号")
    return source, account


def resolve_source(db: Session, raw_token: str | None) -> UsageIngestSource | None:
    """按令牌哈希解析可用的采集端；无效、停用或绑定账号不可用时返回 None。"""
    try:
        source, _ = check_token(db, raw_token)
    except UsageIngestAuthError:
        return None
    return source


def _parse_utc(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 时间格式不正确")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise ValueError(f"{field} 时间格式不正确") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).replace(tzinfo=None)


def _parse_non_negative_int(value: Any, field: str, *, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    if type(value) is not int or value < 0 or value > MAX_VALUE:
        raise ValueError(f"{field} 必须是不超过 {MAX_VALUE} 的非负整数")
    return value


def _parse_row(row: Any, now: datetime) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(row, dict):
        return None, "行格式不正确"
    external_id = row.get("external_id")
    if (
        not isinstance(external_id, str)
        or not external_id.startswith("agy:")
        or len(external_id) > 200
    ):
        return None, "external_id 必须以 agy: 开头且长度不超过 200"
    session_id = row.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        parts = external_id.split(":", 2)
        session_id = parts[1] if len(parts) >= 2 else ""
    session_id = session_id.strip()
    if not session_id or len(session_id) > 128:
        return None, "session_id 不合法"
    model = row.get("model")
    if not isinstance(model, str) or not model.strip() or len(model.strip()) > 128:
        return None, "model 不合法"
    model = model.strip()
    try:
        calls = _parse_non_negative_int(row.get("calls"), "calls")
        input_tokens = _parse_non_negative_int(row.get("input_tokens"), "input_tokens", default=0)
        output_tokens = _parse_non_negative_int(row.get("output_tokens"), "output_tokens", default=0)
        cache_read_tokens = _parse_non_negative_int(
            row.get("cache_read_tokens"), "cache_read_tokens", default=0
        )
        first_at = _parse_utc(row.get("first_at"), "first_at")
        last_at = _parse_utc(row.get("last_at"), "last_at")
    except ValueError as error:
        return None, str(error)
    if first_at > last_at:
        return None, "first_at 不能晚于 last_at"
    if (last_at - now).total_seconds() > MAX_FUTURE_SKEW_MINUTES * 60:
        return None, "时间不能晚于当前时间 10 分钟以上"
    return {
        "external_id": external_id,
        "session_id": session_id,
        "model": model,
        "calls": calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "first_at": first_at,
        "last_at": last_at,
    }, None


def _validate_rows(
    rows: list[Any],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    now = utcnow()
    for row in rows or []:
        parsed, reason = _parse_row(row, now)
        if reason is not None or parsed is None:
            external_id = ""
            if isinstance(row, dict):
                raw_id = row.get("external_id")
                if isinstance(raw_id, str):
                    external_id = raw_id
            rejected.append({"external_id": external_id, "reason": reason or "行格式不正确"})
            continue
        valid.append(parsed)
    return valid, rejected


def _apply_rows(
    db: Session,
    source: UsageIngestSource,
    account: UpstreamAccount,
    valid_rows: list[dict[str, Any]],
    invalid_rejected: list[dict[str, str]],
    *,
    client_ip: str | None,
    user_agent: str | None,
) -> tuple[dict[str, Any], set[date]]:
    ids = [item["external_id"] for item in valid_rows]
    existing: dict[str, RequestLog] = {}
    if ids:
        existing = {
            row.external_id: row
            for row in db.scalars(select(RequestLog).where(RequestLog.external_id.in_(ids))).all()
        }
    inserted = 0
    updated = 0
    unchanged = 0
    rejected = list(invalid_rejected)
    affected: set[date] = set()
    clipped_ip = _clip(client_ip, 64)
    clipped_ua = _clip(user_agent, 512)
    api_key_name = f"采集 · {source.name}"[:128]

    for item in valid_rows:
        external_id = item["external_id"]
        # 与其他模型的 OpenAI 口径对齐：prompt_tokens 包含缓存命中的输入 Token
        prompt_tokens = item["input_tokens"] + item["cache_read_tokens"]
        total_tokens = prompt_tokens + item["output_tokens"]
        row = existing.get(external_id)
        if row is not None:
            if row.account_id != account.id:
                rejected.append({"external_id": external_id, "reason": "记录已归属其他账号"})
                continue
            changed = (
                row.prompt_tokens != prompt_tokens
                or row.completion_tokens != item["output_tokens"]
                or row.total_tokens != total_tokens
                or row.cache_read_tokens != item["cache_read_tokens"]
                or row.turn_count != item["calls"]
                or row.created_at != item["first_at"]
                or row.updated_at != item["last_at"]
            )
            if not changed:
                unchanged += 1
                continue
            old_created_at = row.created_at
            row.prompt_tokens = prompt_tokens
            row.completion_tokens = item["output_tokens"]
            row.total_tokens = total_tokens
            row.cache_read_tokens = item["cache_read_tokens"]
            row.turn_count = item["calls"]
            row.created_at = item["first_at"]
            row.updated_at = item["last_at"]
            affected.add(to_shanghai(item["first_at"]).date())
            if old_created_at is not None and old_created_at != item["first_at"]:
                affected.add(to_shanghai(old_created_at).date())
            updated += 1
            continue

        new_row = RequestLog(
            account_id=account.id,
            account_name=account.name,
            account_source=account.source or "upstream",
            api_key_id=None,
            api_key_name=api_key_name,
            protocol=PROTOCOL,
            model=item["model"],
            requested_model=item["model"],
            stream=False,
            status="success",
            http_status=200,
            prompt_tokens=prompt_tokens,
            completion_tokens=item["output_tokens"],
            total_tokens=total_tokens,
            cache_read_tokens=item["cache_read_tokens"],
            turn_count=item["calls"],
            latency_ms=0,
            last_latency_ms=None,
            session_key=item["session_id"],
            client_name=CLIENT_NAME,
            user_agent=clipped_ua,
            client_ip=clipped_ip,
            created_at=item["first_at"],
            updated_at=item["last_at"],
            external_id=external_id,
        )
        db.add(new_row)
        existing[external_id] = new_row
        affected.add(to_shanghai(item["first_at"]).date())
        inserted += 1

    return {
        "inserted": inserted,
        "updated": updated,
        "unchanged": unchanged,
        "rejected": rejected,
    }, affected


def ingest(
    db: Session,
    source: UsageIngestSource,
    rows: list[Any],
    *,
    client_ip: str | None,
    user_agent: str | None,
    client_version: str | None,
) -> dict[str, Any]:
    """幂等写入一批用量桶，提交后重算受影响的历史日聚合。"""
    source_id = source.id
    valid_rows, invalid_rejected = _validate_rows(rows)
    client_version_text = _clip(client_version, 32)

    result: dict[str, Any] = {
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "rejected": list(invalid_rejected),
    }
    affected: set[date] = set()
    for attempt in range(2):
        try:
            current_source = db.get(UsageIngestSource, source_id)
            if current_source is None:
                raise UsageIngestAuthError(401, "采集令牌缺失或无效")
            account = db.get(UpstreamAccount, current_source.account_id)
            if account is None:
                raise UsageIngestAuthError(403, "绑定的上游账号已删除")
            if account.provider != PROTOCOL:
                raise UsageIngestAuthError(403, "绑定账号不是 Antigravity 账号")
            result, affected = _apply_rows(
                db,
                current_source,
                account,
                valid_rows,
                invalid_rejected,
                client_ip=client_ip,
                user_agent=user_agent,
            )
            db.flush()
            db.commit()
            break
        except IntegrityError:
            db.rollback()
            if attempt == 1:
                raise
        except Exception:
            db.rollback()
            raise

    current_source = db.get(UsageIngestSource, source_id)
    if current_source is not None:
        current_source.last_seen_at = utcnow()
        current_source.last_ip = _clip(client_ip, 64)
        current_source.last_client_version = client_version_text
        current_source.last_batch_rows = len(rows or [])
        db.commit()

    if affected:
        try:
            dashboard_stats.recompute_days(db, affected)
        except Exception as error:  # 统计失败不影响上报结果
            db.rollback()
            print(f"[usage-ingest] 重算日聚合失败: {error}")

    return result
