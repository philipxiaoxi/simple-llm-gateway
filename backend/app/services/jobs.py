from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.clock import utcnow
from app.config import get_settings
from app.db import get_session_factory
from app.services import dashboard_stats as dashboard_stats_service
from app.services import gemini_oauth, grok_oauth, model_caps, quota, read_cache
from app.services import leaderboard as leaderboard_service
from app.services import mcp_stats as mcp_stats_service
from app.services.job_settings import get_job_int, get_job_params, update_job_params


class JobBusyError(RuntimeError):
    pass


JOB_CATALOG = "catalog"
JOB_QUOTA = "quota"
JOB_OAUTH = "oauth"
JOB_LEADERBOARD = "leaderboard"
JOB_DASHBOARD_STATS = "dashboard_stats"
LOOP_JOBS = (JOB_CATALOG, JOB_QUOTA, JOB_OAUTH, JOB_LEADERBOARD, JOB_DASHBOARD_STATS)
ALL_JOBS = LOOP_JOBS

PARAM_LIMITS: dict[str, tuple[int, int]] = {
    "interval_seconds": (60, 604800),
    "ttl_seconds": (60, 604800),
    "min_refresh_seconds": (0, 86400),
    "soon_seconds": (60, 86400),
}

PARAM_LABELS = {
    "interval_seconds": "刷新间隔（秒）",
    "ttl_seconds": "缓存有效期（秒）",
    "min_refresh_seconds": "最短刷新间隔（秒）",
    "soon_seconds": "提前刷新（秒）",
}

JOB_META = {
    JOB_CATALOG: {
        "name": "模型目录缓存",
        "description": "从 models.dev 拉取模型上下文、输出上限和模态，供获取模型与榜单补全使用。",
        "kind": "loop",
        "source_url": model_caps.MODELS_DEV_URL,
    },
    JOB_QUOTA: {
        "name": "上游额度刷新",
        "description": "按间隔扫描启用中的上游账号，拉取余额或用量。",
        "kind": "loop",
        "source_url": None,
    },
    JOB_OAUTH: {
        "name": "OAuth Token 刷新",
        "description": "在 access token 即将过期时，用 refresh token 换新。",
        "kind": "loop",
        "source_url": None,
    },
    JOB_LEADERBOARD: {
        "name": "模型榜缓存",
        "description": "按间隔从 AIHOT 拉取总榜。管理端和公开页只读缓存，立即请求可强制拉取。",
        "kind": "loop",
        "source_url": None,
    },
    JOB_DASHBOARD_STATS: {
        "name": "概览图表刷新",
        "description": "按间隔把概览与 MCP 调用图表聚合写入数据库。打开页面只读快照，不再现场扫表。",
        "kind": "loop",
        "source_url": None,
    },
}


@dataclass
class JobRuntime:
    running: bool = False
    last_started_at: datetime | None = None
    last_finished_at: datetime | None = None
    last_ok: bool | None = None
    last_message: str | None = None
    error_message: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


_runtime: dict[str, JobRuntime] = {job_id: JobRuntime() for job_id in ALL_JOBS}
_locks: dict[str, asyncio.Lock] = {}
_wake_events: dict[str, asyncio.Event] = {}
_wake_reasons: dict[str, str] = {}
_loop_tasks: list[asyncio.Task] = []


def reset_jobs() -> None:
    global _runtime, _locks, _wake_events, _wake_reasons, _loop_tasks
    _runtime = {job_id: JobRuntime() for job_id in ALL_JOBS}
    _locks = {}
    _wake_events = {}
    _wake_reasons = {}
    _loop_tasks = []
    read_cache.reset_read_caches()


def get_job_runtime(job_id: str) -> JobRuntime:
    return _runtime[job_id]


def _lock(job_id: str) -> asyncio.Lock:
    lock = _locks.get(job_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[job_id] = lock
    return lock


def _event(job_id: str) -> asyncio.Event:
    event = _wake_events.get(job_id)
    if event is None:
        event = asyncio.Event()
        _wake_events[job_id] = event
    return event


def humanize_seconds(seconds: int) -> str:
    value = max(0, int(seconds))
    if value < 60:
        return f"{value} 秒"
    if value % 86400 == 0:
        days = value // 86400
        return f"{days} 天"
    if value % 3600 == 0:
        hours = value // 3600
        return f"{hours} 小时"
    if value % 60 == 0:
        minutes = value // 60
        return f"{minutes} 分钟"
    if value >= 86400:
        days = value / 86400
        return f"{days:.1f} 天"
    if value >= 3600:
        hours = value / 3600
        return f"{hours:.1f} 小时"
    minutes = value / 60
    return f"{minutes:.1f} 分钟"


def _validate_param(key: str, value: int) -> int:
    bounds = PARAM_LIMITS.get(key)
    if bounds is None:
        raise ValueError(f"不支持的参数 {key}")
    low, high = bounds
    if value < low or value > high:
        raise ValueError(f"{PARAM_LABELS.get(key, key)} 需要在 {low} 到 {high} 之间")
    return value


def apply_job_params(job_id: str, payload: dict[str, Any]) -> dict[str, int]:
    if job_id not in JOB_META:
        raise ValueError("任务不存在")
    allowed = get_job_params(job_id)
    cleaned: dict[str, Any] = {}
    for key, raw in payload.items():
        if key not in allowed or raw is None:
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError) as error:
            raise ValueError(f"{PARAM_LABELS.get(key, key)} 必须是整数") from error
        cleaned[key] = _validate_param(key, value)
    updated = update_job_params(job_id, cleaned)
    if job_id in LOOP_JOBS:
        _wake(job_id, "reload")
    # 快照里的 ttl_seconds / cache_expires_at 由参数推导，改参数后必须重算
    read_cache.invalidate_job_snapshot(job_id)
    return updated


def _wake(job_id: str, reason: str) -> None:
    _wake_reasons[job_id] = reason
    _event(job_id).set()


def request_run(job_id: str) -> None:
    _wake(job_id, "run")


def reset_loop_wait(job_id: str) -> None:
    if job_id in LOOP_JOBS:
        _wake(job_id, "reload")


async def _wait_next(job_id: str) -> str:
    timeout = max(60, get_job_int(job_id, "interval_seconds", 3600))
    event = _event(job_id)
    event.clear()
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
        return _wake_reasons.pop(job_id, "run")
    except TimeoutError:
        return "interval"


def _refresh_dashboard_stats_snapshots() -> tuple[int, int]:
    """同步聚合概览与 MCP 图表。

    正式服日志库很大时，这一轮聚合可能持续数分钟。调用方必须把它放到工作线程，
    否则会占住事件循环，连静态资源和健康检查都无法响应。
    """
    session = get_session_factory()()
    try:
        refreshed = dashboard_stats_service.refresh_all(session)
        mcp_refreshed = mcp_stats_service.refresh_all(session)
    finally:
        session.close()
    return refreshed, mcp_refreshed


async def _execute(job_id: str) -> dict[str, Any]:
    if job_id == JOB_CATALOG:
        before = model_caps.catalog_cache_info().get("fetched_at")
        await model_caps.refresh_catalog_index(force=True)
        info = model_caps.catalog_cache_info()
        count = int(info.get("model_count") or 0)
        fetched_at = info.get("fetched_at")
        if info.get("ok") and fetched_at is not None and fetched_at != before:
            return {"message": f"已缓存 {count} 个模型", "model_count": count}
        if info.get("ok"):
            raise RuntimeError(f"拉取 models.dev 失败，沿用缓存 {count} 个模型")
        raise RuntimeError("拉取 models.dev 失败")
    if job_id == JOB_QUOTA:
        refreshed = await quota.refresh_due_quotas()
        return {"message": f"已刷新 {refreshed} 个账号额度", "refreshed": refreshed}
    if job_id == JOB_OAUTH:
        refreshed = await grok_oauth.refresh_expiring_oauth_tokens()
        refreshed += await gemini_oauth.refresh_expiring_tokens()
        return {"message": f"已刷新 {refreshed} 个 OAuth Token", "refreshed": refreshed}
    if job_id == JOB_LEADERBOARD:
        session = get_session_factory()()
        try:
            payload = await leaderboard_service.get_leaderboard(session, force=True, ignore_cooldown=True)
        finally:
            session.close()
        total = int(payload.get("total") or 0)
        error_message = payload.get("error_message")
        if error_message:
            # 即使有旧缓存可以继续给页面兜底，这一轮刷新也算失败：否则任务面板会一直显示
            # “正常”，把上游改版/网络故障藏起来（缓存时间停在几天前也没人发现）。
            if total:
                raise RuntimeError(f"{error_message}（沿用缓存 {total} 条榜单）")
            raise RuntimeError(str(error_message))
        return {"message": f"已缓存 {total} 条榜单", "total": total}
    if job_id == JOB_DASHBOARD_STATS:
        refreshed, mcp_refreshed = await asyncio.to_thread(_refresh_dashboard_stats_snapshots)
        return {
            "message": f"已刷新 {refreshed} 个区间的概览图表、{mcp_refreshed} 个区间的 MCP 图表",
            "refreshed": refreshed,
            "mcp_refreshed": mcp_refreshed,
        }
    raise ValueError("任务不存在")


async def run_job(job_id: str) -> dict[str, Any]:
    if job_id not in JOB_META:
        raise ValueError("任务不存在")
    lock = _lock(job_id)
    if lock.locked():
        raise JobBusyError("任务正在运行")
    async with lock:
        state = _runtime[job_id]
        state.running = True
        state.last_started_at = utcnow()
        state.error_message = None
        try:
            extra = await _execute(job_id)
            state.last_ok = True
            state.last_message = str(extra.get("message") or "已完成")
            state.error_message = None
            state.extra = extra
            return extra
        except Exception as error:
            state.last_ok = False
            state.last_message = None
            state.error_message = str(error)
            raise
        finally:
            state.running = False
            state.last_finished_at = utcnow()
            read_cache.invalidate_job_snapshot(job_id)


def _stats_snapshot_ready(session) -> bool:
    """概览/MCP 快照与请求日志日聚合是否都已就绪。"""
    for days in dashboard_stats_service.snapshot_days():
        row = session.get(dashboard_stats_service.StatsRow, days)
        if row is None or not row.payload_json or row.payload_json == "{}":
            return False
    for days in mcp_stats_service.snapshot_days():
        row = session.get(mcp_stats_service.StatsRow, days)
        if row is None or not mcp_stats_service.snapshot_is_current(row.payload_json):
            return False
    # 日聚合结构升级后要补一次历史回填，否则仪表盘累计值会继续走实时全表扫描
    return dashboard_stats_service.rollups_complete(session)


async def _catch_up_stale_cache(job_id: str) -> None:
    """循环任务启动时的一次性补偿。

    图表与模型榜只读缓存，缓存过期/为空时页面就一直停在旧数据上；如果只靠间隔唤醒，
    重启后还得再等满一个间隔（默认 30 分钟 / 12 小时）才恢复。这里在进循环前先补一次。
    """
    if job_id == JOB_LEADERBOARD:
        session = get_session_factory()()
        try:
            fresh = leaderboard_service.cache_is_fresh(leaderboard_service.latest_snapshot(session))
        finally:
            session.close()
        if fresh:
            return
    elif job_id == JOB_DASHBOARD_STATS:
        session = get_session_factory()()
        try:
            ready = _stats_snapshot_ready(session)
        finally:
            session.close()
        if ready:
            return
    else:
        return
    with suppress(Exception):
        await run_job(job_id)


async def run_job_loop(job_id: str) -> None:
    # 启动后先等间隔，避免发版立刻四任务同时跑；手动唤醒（reason=run）仍立即执行。
    await _catch_up_stale_cache(job_id)
    while True:
        while True:
            reason = await _wait_next(job_id)
            if reason != "reload":
                break
        with suppress(Exception):
            await run_job(job_id)


def start_job_loops() -> list[asyncio.Task]:
    global _loop_tasks
    tasks = [asyncio.create_task(run_job_loop(job_id)) for job_id in LOOP_JOBS]
    _loop_tasks = tasks
    return tasks


def _expires_at(fetched_at: datetime | None, ttl_seconds: int) -> datetime | None:
    if fetched_at is None:
        return None
    return fetched_at + timedelta(seconds=max(0, ttl_seconds))


def _next_run_at(job_id: str, state: JobRuntime, interval: int) -> datetime | None:
    if JOB_META[job_id]["kind"] != "loop":
        return None
    if state.running:
        return None
    if state.last_finished_at is None:
        return utcnow() + timedelta(seconds=interval)
    return state.last_finished_at + timedelta(seconds=interval)


def _param_specs(job_id: str) -> list[dict[str, Any]]:
    if JOB_META[job_id]["kind"] != "loop":
        return []
    params = get_job_params(job_id)
    items: list[dict[str, Any]] = []
    for key, value in params.items():
        low, high = PARAM_LIMITS[key]
        items.append(
            {
                "key": key,
                "label": PARAM_LABELS[key],
                "value": value,
                "min": low,
                "max": high,
                "hint": humanize_seconds(value),
            }
        )
    return items


def _catalog_snapshot() -> dict[str, Any]:
    info = model_caps.catalog_cache_info()
    interval = get_job_int(JOB_CATALOG, "interval_seconds", 172800)
    fetched_at = info.get("fetched_at")
    return {
        "cache_fetched_at": fetched_at,
        "cache_expires_at": _expires_at(fetched_at, interval),
        "cache_ok": bool(info.get("ok")),
        "model_count": info.get("model_count") or 0,
        "ttl_seconds": interval,
    }


def _quota_snapshot() -> dict[str, Any]:
    interval = get_job_int(JOB_QUOTA, "interval_seconds", 3600)
    session = get_session_factory()()
    try:
        due = quota.accounts_due_for_quota_refresh(session)
        rows = quota.quota_account_stats(session)
    finally:
        session.close()
    return {
        "due_count": len(due),
        "account_count": rows["account_count"],
        "oldest_quota_at": rows["oldest_quota_at"],
        "newest_quota_at": rows["newest_quota_at"],
        "ttl_seconds": interval,
        "cache_fetched_at": rows["newest_quota_at"],
        "cache_expires_at": _expires_at(rows["newest_quota_at"], interval) if rows["newest_quota_at"] else None,
    }


def _oauth_snapshot() -> dict[str, Any]:
    interval = get_job_int(JOB_OAUTH, "interval_seconds", 600)
    soon = get_job_int(JOB_OAUTH, "soon_seconds", 1200)
    session = get_session_factory()()
    try:
        stats = grok_oauth.oauth_token_stats(session, soon_seconds=soon)
        google_due = len(gemini_oauth.accounts_due_for_refresh(session, soon_seconds=soon))
        stats["due_count"] = int(stats["due_count"]) + google_due
    finally:
        session.close()
    return {
        "due_count": stats["due_count"],
        "token_count": stats["token_count"],
        "earliest_expires_at": stats["earliest_expires_at"],
        "ttl_seconds": interval,
        "cache_fetched_at": stats["latest_updated_at"],
        "cache_expires_at": stats["earliest_expires_at"],
    }


def _dashboard_stats_snapshot() -> dict[str, Any]:
    interval = get_job_int(JOB_DASHBOARD_STATS, "interval_seconds", 1800)
    session = get_session_factory()()
    try:
        latest = None
        ready = 0
        for days in dashboard_stats_service.snapshot_days():
            row = session.get(dashboard_stats_service.StatsRow, days)
            if row is None or not row.payload_json or row.payload_json == "{}":
                continue
            ready += 1
            if latest is None or row.computed_at > latest:
                latest = row.computed_at
        mcp_ready = 0
        for days in mcp_stats_service.snapshot_days():
            row = session.get(mcp_stats_service.StatsRow, days)
            if row is None or not row.payload_json or row.payload_json == "{}":
                continue
            mcp_ready += 1
            if latest is None or row.computed_at > latest:
                latest = row.computed_at
    finally:
        session.close()
    return {
        "cache_fetched_at": latest,
        "cache_expires_at": _expires_at(latest, interval) if latest else None,
        "cache_ok": ready > 0 and mcp_ready > 0,
        "ttl_seconds": interval,
        "ready": ready,
        "buckets": len(dashboard_stats_service.snapshot_days()),
        "mcp_ready": mcp_ready,
        "mcp_buckets": len(mcp_stats_service.snapshot_days()),
    }


def _leaderboard_snapshot() -> dict[str, Any]:
    ttl = get_job_int(JOB_LEADERBOARD, "interval_seconds", get_settings().aihot_leaderboard_ttl_seconds)
    session = get_session_factory()()
    try:
        snapshot = leaderboard_service.latest_snapshot(session)
    finally:
        session.close()
    fetched_at = snapshot.fetched_at if snapshot else None
    total = 0
    if snapshot and snapshot.entries_json:
        try:
            loaded = json.loads(snapshot.entries_json)
            if isinstance(loaded, list):
                total = len(loaded)
        except Exception:
            total = 0
    stale = bool(snapshot) and not leaderboard_service.cache_is_fresh(snapshot)
    return {
        "cache_fetched_at": fetched_at,
        "cache_expires_at": _expires_at(fetched_at, ttl),
        "cache_ok": bool(snapshot and snapshot.entries_json and snapshot.entries_json != "[]"),
        "stale": stale,
        "total": total,
        "ttl_seconds": ttl,
        "source_url": get_settings().aihot_leaderboard_url,
        "error_message": snapshot.error_message if snapshot else None,
    }


_SNAPSHOTTERS = {
    JOB_CATALOG: _catalog_snapshot,
    JOB_QUOTA: _quota_snapshot,
    JOB_OAUTH: _oauth_snapshot,
    JOB_LEADERBOARD: _leaderboard_snapshot,
    JOB_DASHBOARD_STATS: _dashboard_stats_snapshot,
}


def _snapshot_for(job_id: str) -> dict[str, Any]:
    """任务快照里都是要扫库/读大文件的数字，按请求惰性缓存（默认 30 分钟）。

    运行时状态（running / last_* / next_run_at）不缓存，单独实时读。
    """
    return read_cache.jobs_cache.get_or_compute(job_id, lambda: _SNAPSHOTTERS[job_id]())


def refresh_job_snapshots() -> None:
    """面板上的「刷新状态」按钮：丢弃缓存，下一次读取全部重算。"""
    read_cache.invalidate_jobs_snapshots()


def list_jobs() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for job_id in ALL_JOBS:
        meta = JOB_META[job_id]
        state = _runtime[job_id]
        params = get_job_params(job_id)
        interval = int(params.get("interval_seconds") or params.get("ttl_seconds") or 0)
        snapshot = _snapshot_for(job_id)
        source_url = snapshot.get("source_url") or meta.get("source_url")
        error_message = state.error_message or snapshot.get("error_message")
        running = state.running
        items.append(
            {
                "id": job_id,
                "name": meta["name"],
                "description": meta["description"],
                "kind": meta["kind"],
                "source_url": source_url,
                "running": running,
                "last_started_at": state.last_started_at,
                "last_finished_at": state.last_finished_at,
                "last_ok": state.last_ok,
                "last_message": state.last_message,
                "error_message": error_message,
                "next_run_at": _next_run_at(job_id, state, interval),
                "cache_fetched_at": snapshot.get("cache_fetched_at"),
                "cache_expires_at": snapshot.get("cache_expires_at"),
                "cache_ok": snapshot.get("cache_ok"),
                "ttl_seconds": snapshot.get("ttl_seconds") or interval,
                "params": _param_specs(job_id),
                "details": {
                    key: (value.isoformat() if isinstance(value, datetime) else value)
                    for key, value in snapshot.items()
                    if key
                    not in {
                        "cache_fetched_at",
                        "cache_expires_at",
                        "cache_ok",
                        "ttl_seconds",
                        "source_url",
                        "error_message",
                    }
                },
            }
        )
    return items
