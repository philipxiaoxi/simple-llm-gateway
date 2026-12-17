"""本机 Antigravity 用量采集端的公开接收接口与下载入口。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.db import get_db
from app.login_gate import LoginGate, LoginLocked
from app.schemas import UsageIngestRequest
from app.services import usage_ingest as service
from app.services.client_meta import client_meta

router = APIRouter(prefix="/api/usage", tags=["usage-ingest"])
download_router = APIRouter(prefix="/downloads", tags=["downloads"])

MAX_BODY_BYTES = 5 * 1024 * 1024
# 与登录限流分开计数：按 IP 10 次失败 / 15 分钟锁定
ingest_gate = LoginGate(max_failures=10, window_seconds=15 * 60, lockout_seconds=15 * 60)


def _request_meta(request: Request) -> dict[str, str | None]:
    return client_meta(
        dict(request.headers),
        peer=request.client.host if request.client else None,
    )


def _bearer_token(request: Request) -> str:
    raw = (request.headers.get("authorization") or "").strip()
    scheme, separator, value = raw.partition(" ")
    if not separator or scheme.lower() != "bearer":
        return ""
    return value.strip()


def _require_source(request: Request, db: Session):
    meta = _request_meta(request)
    client = meta.get("client_ip") or (request.client.host if request.client else "unknown")
    try:
        ingest_gate.check(client)
    except LoginLocked as error:
        raise HTTPException(
            status_code=429,
            detail="采集端认证失败次数过多，请稍后再试",
            headers={"Retry-After": str(error.retry_after)},
        ) from error
    try:
        source, account = service.check_token(db, _bearer_token(request))
    except service.UsageIngestAuthError as error:
        ingest_gate.fail(client)
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    ingest_gate.succeed(client)
    return source, account, meta


@router.get("/ingest/ping")
def ping_ingest(request: Request, db: Session = Depends(get_db)) -> dict:
    source, account, _ = _require_source(request, db)
    return {"ok": True, "account_name": account.name, "source_name": source.name}


@router.post("/ingest")
async def ingest_usage(request: Request, db: Session = Depends(get_db)) -> dict:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail="请求体超过 5 MB 限制")
        except ValueError:
            pass
    source, account, meta = _require_source(request, db)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="请求体超过 5 MB 限制")
    try:
        raw = json.loads(body.decode("utf-8")) if body else None
    except (ValueError, UnicodeDecodeError) as error:
        raise HTTPException(status_code=422, detail="请求参数不合法") from error
    if not isinstance(raw, dict):
        raise HTTPException(status_code=422, detail="请求参数不合法")
    try:
        payload = UsageIngestRequest.model_validate(raw)
    except ValidationError as error:
        raise HTTPException(status_code=422, detail="请求参数不合法") from error
    if len(payload.rows) > service.MAX_ROWS_PER_BATCH:
        raise HTTPException(status_code=413, detail=f"单批最多上报 {service.MAX_ROWS_PER_BATCH} 行")
    try:
        return await run_in_threadpool(
            service.ingest,
            db,
            source,
            payload.rows,
            client_ip=meta.get("client_ip"),
            user_agent=meta.get("user_agent"),
            client_version=payload.version,
        )
    except service.UsageIngestAuthError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error


_DOWNLOAD_FILES = {
    "install-antigravity-collector.ps1": "install-antigravity-collector.ps1",
    "antigravity-usage-collector.py": "antigravity_usage_collector.py",
}


def _scripts_dir() -> Path | None:
    here = Path(__file__).resolve()
    for base in (here.parents[3], here.parents[2]):
        candidate = base / "scripts"
        if candidate.is_dir() and (candidate / "antigravity_usage_collector.py").is_file():
            return candidate
    return None


@download_router.get("/{filename}")
def download_script(filename: str) -> FileResponse:
    target = _DOWNLOAD_FILES.get(filename)
    if target is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    scripts = _scripts_dir()
    if scripts is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    path = scripts / target
    if not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(path, filename=filename, media_type="text/plain; charset=utf-8")
