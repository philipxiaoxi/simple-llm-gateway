"""Antigravity 本机用量采集端的管理接口。"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.clock import SHANGHAI_TZ, utcnow
from app.crypto import hash_api_key, key_prefix
from app.db import get_db
from app.deps import get_current_admin
from app.models import RequestLog, UpstreamAccount, UsageIngestSource
from app.schemas import (
    UsageSourceCreate,
    UsageSourceCreated,
    UsageSourceOut,
    UsageSourceUpdate,
    UsageSummaryDayOut,
    UsageSummaryModelOut,
    UsageSummaryOut,
)

router = APIRouter(prefix="/api/admin", tags=["admin-usage-ingest"], dependencies=[Depends(get_current_admin)])


def _get_account(db: Session, account_id: int) -> UpstreamAccount:
    account = db.get(UpstreamAccount, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="上游账号不存在")
    return account


def _get_source(db: Session, account_id: int, source_id: int) -> UsageIngestSource:
    source = db.scalar(
        select(UsageIngestSource).where(
            UsageIngestSource.id == source_id,
            UsageIngestSource.account_id == account_id,
        )
    )
    if source is None:
        raise HTTPException(status_code=404, detail="采集端不存在")
    return source


def _source_out(source: UsageIngestSource) -> UsageSourceOut:
    return UsageSourceOut(
        id=source.id,
        account_id=source.account_id,
        name=source.name,
        token_prefix=source.token_prefix,
        enabled=bool(source.enabled),
        last_seen_at=source.last_seen_at,
        last_ip=source.last_ip,
        last_client_version=source.last_client_version,
        last_batch_rows=source.last_batch_rows,
        created_at=source.created_at,
    )


@router.get("/accounts/{account_id}/usage-sources", response_model=list[UsageSourceOut])
def list_usage_sources(account_id: int, db: Session = Depends(get_db)) -> list[UsageSourceOut]:
    _get_account(db, account_id)
    rows = db.scalars(
        select(UsageIngestSource)
        .where(UsageIngestSource.account_id == account_id)
        .order_by(UsageIngestSource.id)
    ).all()
    return [_source_out(row) for row in rows]


@router.post("/accounts/{account_id}/usage-sources", response_model=UsageSourceCreated)
def create_usage_source(
    account_id: int,
    payload: UsageSourceCreate,
    db: Session = Depends(get_db),
) -> UsageSourceCreated:
    account = _get_account(db, account_id)
    if account.provider != "antigravity":
        raise HTTPException(status_code=400, detail="只有 Antigravity 账号可以创建用量采集端")
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="请填写采集端名称")
    token = "agy-" + secrets.token_urlsafe(32)
    source = UsageIngestSource(
        account_id=account.id,
        name=name[:64],
        token_hash=hash_api_key(token),
        token_prefix=key_prefix(token),
        enabled=True,
        created_at=utcnow(),
    )
    db.add(source)
    db.flush()
    return UsageSourceCreated(**_source_out(source).model_dump(), token=token)


@router.patch("/accounts/{account_id}/usage-sources/{source_id}", response_model=UsageSourceOut)
def update_usage_source(
    account_id: int,
    source_id: int,
    payload: UsageSourceUpdate,
    db: Session = Depends(get_db),
) -> UsageSourceOut:
    _get_account(db, account_id)
    source = _get_source(db, account_id, source_id)
    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="请填写采集端名称")
        source.name = name[:64]
    if payload.enabled is not None:
        source.enabled = payload.enabled
    db.flush()
    return _source_out(source)


@router.delete("/accounts/{account_id}/usage-sources/{source_id}")
def delete_usage_source(account_id: int, source_id: int, db: Session = Depends(get_db)) -> dict[str, bool]:
    _get_account(db, account_id)
    source = _get_source(db, account_id, source_id)
    db.delete(source)
    return {"ok": True}


@router.get("/accounts/{account_id}/usage-summary", response_model=UsageSummaryOut)
def usage_summary(
    account_id: int,
    days: int = Query(default=30, ge=1, le=365),
    db: Session = Depends(get_db),
) -> UsageSummaryOut:
    account = _get_account(db, account_id)
    today = datetime.now(SHANGHAI_TZ).date()
    start_day = today - timedelta(days=days - 1)
    start_utc = datetime.combine(start_day, time.min, tzinfo=SHANGHAI_TZ).astimezone(UTC).replace(tzinfo=None)
    end_utc = datetime.combine(today + timedelta(days=1), time.min, tzinfo=SHANGHAI_TZ).astimezone(UTC).replace(
        tzinfo=None
    )
    window = (
        RequestLog.account_id == account.id,
        RequestLog.protocol == "antigravity",
        RequestLog.created_at >= start_utc,
        RequestLog.created_at < end_utc,
    )
    calls_expr = func.coalesce(func.sum(func.coalesce(RequestLog.turn_count, 1)), 0)
    input_expr = func.coalesce(func.sum(func.coalesce(RequestLog.prompt_tokens, 0)), 0)
    output_expr = func.coalesce(func.sum(func.coalesce(RequestLog.completion_tokens, 0)), 0)
    cache_expr = func.coalesce(func.sum(func.coalesce(RequestLog.cache_read_tokens, 0)), 0)
    day_expr = func.strftime("%Y-%m-%d", RequestLog.created_at, "+8 hours")
    model_expr = func.coalesce(func.nullif(RequestLog.model, ""), "未知模型")

    day_rows = db.execute(
        select(day_expr, calls_expr, input_expr, output_expr, cache_expr)
        .where(*window)
        .group_by(day_expr)
        .order_by(day_expr)
    ).all()
    model_rows = db.execute(
        select(model_expr, calls_expr, input_expr, output_expr, cache_expr)
        .where(*window)
        .group_by(model_expr)
        .order_by(calls_expr.desc(), model_expr)
    ).all()

    daily = [
        UsageSummaryDayOut(
            day=str(day),
            calls=int(calls or 0),
            input_tokens=int(input_tokens or 0),
            output_tokens=int(output_tokens or 0),
            cache_read_tokens=int(cache_read or 0),
        )
        for day, calls, input_tokens, output_tokens, cache_read in day_rows
    ]
    models = [
        UsageSummaryModelOut(
            model=str(model),
            calls=int(calls or 0),
            input_tokens=int(input_tokens or 0),
            output_tokens=int(output_tokens or 0),
            cache_read_tokens=int(cache_read or 0),
        )
        for model, calls, input_tokens, output_tokens, cache_read in model_rows
    ]
    return UsageSummaryOut(
        account_id=account.id,
        days=days,
        calls=sum(item.calls for item in daily),
        input_tokens=sum(item.input_tokens for item in daily),
        output_tokens=sum(item.output_tokens for item in daily),
        cache_read_tokens=sum(item.cache_read_tokens for item in daily),
        daily=daily,
        models=models,
    )
