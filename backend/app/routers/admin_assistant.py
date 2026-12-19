from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.assistant.agent import _prepare_turn, run_turn
from app.assistant.api_catalog import get_operation, page_directory
from app.assistant.api_client import execute_api
from app.assistant.attachments import (
    attachment_payload,
    cleanup_expired_attachments,
    delete_owned_attachment,
    get_owned_attachment,
    list_conversation_attachments,
    resolve_attachment_local_path,
    save_uploaded_attachment,
    verify_attachment_token,
)
from app.assistant.context import compact_conversation_history
from app.assistant.links import public_origin_from_request, rewrite_public_links
from app.assistant.mcp_bridge import invoke_for_admin
from app.assistant.run_manager import run_manager
from app.assistant.sandbox import SANDBOX_DEFAULT_WORKDIR, SandboxError, sandbox_manager
from app.assistant.skills_bridge import parse_enabled_skills
from app.assistant.store import (
    append_message,
    approval_payload,
    claim_approval,
    conversation_payload,
    create_conversation,
    delete_conversation,
    effective_execution_mode,
    get_approval,
    get_conversation,
    list_conversations,
    mark_approval,
    model_options,
    pending_approval,
    pending_approvals,
    public_model_presets,
    rename_conversation,
    settings_payload,
    settings_row,
    truncate_messages_from,
    update_conversation_mode,
    update_conversation_model,
    update_conversation_skills,
    update_settings,
)
from app.assistant.suggestions import DEFAULT_SUGGESTIONS, build_suggestions
from app.assistant.tools import (
    build_tool_defs,
    invalidate_keys_for_mcp,
    invalidate_keys_for_path,
    llm_result,
    load_multipart_attachment,
)
from app.capabilities.base import CapabilityError
from app.clock import utcnow
from app.db import get_db, get_session_factory
from app.deps import get_current_admin
from app.models import Admin, AssistantApproval, AssistantAttachment, AssistantMessage, UpstreamAccount
from app.services.permission_guard import has_permission, permissions_for_admin

router = APIRouter(
    prefix="/api/admin/assistant",
    tags=["admin-assistant"],
    dependencies=[Depends(get_current_admin)],
)

# 免 Bearer 头的签名文件直链路由（浏览器 <img>/<audio>/<video>/<a> 无法带 Authorization 头）
asset_router = APIRouter(prefix="/api/admin/assistant", tags=["admin-assistant-files"])

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _error(message: str, status_code: int = 400) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"error": {"type": "invalid_request", "message": message}},
    )


def _sse(event: str, data: dict, seq: int | None = None) -> bytes:
    prefix = f"id: {seq}\n" if seq is not None else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n".encode()


def _request_token(request: Request) -> str:
    value = request.headers.get("authorization", "")
    if value.lower().startswith("bearer "):
        return value.split(" ", 1)[1].strip()
    raise HTTPException(
        status_code=401,
        detail={"error": {"type": "authentication_error", "message": "缺少登录令牌"}},
    )


async def _next_event(iterator):
    try:
        return await iterator.__anext__()
    except StopAsyncIteration:
        return None


async def _with_heartbeat_seq(events, interval: float = 10.0):
    iterator = events.__aiter__()
    pending = asyncio.ensure_future(_next_event(iterator))
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield b": ping\n\n"
                continue
            item = pending.result()
            if item is None:
                break
            seq, event_name, payload = item
            yield _sse(event_name, payload, seq=seq)
            pending = asyncio.ensure_future(_next_event(iterator))
    finally:
        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        close = getattr(iterator, "aclose", None)
        if close is not None:
            with suppress(Exception):
                await close()


async def _with_heartbeat(events, interval: float = 10.0):
    iterator = events.__aiter__()
    pending = asyncio.ensure_future(_next_event(iterator))
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield b": ping\n\n"
                continue
            item = pending.result()
            if item is None:
                break
            yield _sse(item[0], item[1])
            pending = asyncio.ensure_future(_next_event(iterator))
    finally:
        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        close = getattr(iterator, "aclose", None)
        if close is not None:
            with suppress(Exception):
                await close()


async def _upload_chunks(upload: UploadFile):
    while chunk := await upload.read(64 * 1024):
        yield chunk


@router.get("/settings")
def get_assistant_settings(db: Session = Depends(get_db)):
    return settings_payload(db)


@router.put("/settings")
def put_assistant_settings(payload: dict | None = None, db: Session = Depends(get_db)):
    try:
        result = update_settings(db, payload or {})
        db.commit()
        return result
    except ValueError as error:
        db.rollback()
        raise _error(str(error)) from error


@router.get("/models")
def get_assistant_models(db: Session = Depends(get_db)):
    return {"items": model_options(db)}


@router.get("/presets")
def get_assistant_presets(db: Session = Depends(get_db)):
    return {"items": public_model_presets(db)}


@router.get("/sandbox/status")
async def get_sandbox_status(
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    permissions = permissions_for_admin(db, admin)
    row = settings_row(db)
    status = await sandbox_manager.health_status()
    allow_sandbox = bool(getattr(row, "allow_sandbox", False)) if row else False
    allow_network = bool(getattr(row, "sandbox_allow_network", False)) if row else False
    require_approval = bool(getattr(row, "sandbox_require_approval", False)) if row else False
    has_perm = has_permission(permissions, "assistant:sandbox")
    return {
        **status,
        "allow_sandbox": allow_sandbox,
        "sandbox_allow_network": allow_network,
        "sandbox_require_approval": require_approval,
        "has_permission": has_perm,
        "ready": bool(
            status.get("configured")
            and status.get("reachable")
            and status.get("image_ready") is not False
            and allow_sandbox
            and has_perm
        ),
    }


@router.post("/conversations/{conversation_id}/sandbox/reset")
async def reset_conversation_sandbox(
    conversation_id: str,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    _owned_conversation(db, admin, conversation_id)
    existed = await sandbox_manager.reset_session(conversation_id)
    return {"conversation_id": conversation_id, "reset": True, "was_running": existed}


@router.patch("/conversations/{conversation_id}/sandbox")
async def update_conversation_sandbox_lifecycle(
    conversation_id: str,
    payload: dict | None = None,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """续期或设置当前会话运行中沙箱容器的过期时间。"""
    _owned_conversation(db, admin, conversation_id)
    body = payload or {}
    extend_raw = body.get("extend_seconds")
    ttl_raw = body.get("ttl_seconds")
    extend_seconds: int | None = None
    ttl_seconds: int | None = None
    try:
        if extend_raw is not None:
            if isinstance(extend_raw, bool):
                raise ValueError
            extend_seconds = int(extend_raw)
        if ttl_raw is not None:
            if isinstance(ttl_raw, bool):
                raise ValueError
            ttl_seconds = int(ttl_raw)
    except (TypeError, ValueError) as error:
        raise _error("extend_seconds / ttl_seconds 必须是整数秒数", status_code=422) from error
    try:
        state = await sandbox_manager.update_session_lifecycle(
            conversation_id,
            extend_seconds=extend_seconds,
            ttl_seconds=ttl_seconds,
        )
    except SandboxError as error:
        status = 404 if "没有运行中" in str(error) else 422
        raise _error(str(error), status_code=status) from error
    return {"conversation_id": conversation_id, **state}


@router.delete("/conversations/{conversation_id}/sandbox")
async def stop_conversation_sandbox(
    conversation_id: str,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """立即结束并销毁当前会话的沙箱容器（暂存区文件不受影响）。"""
    _owned_conversation(db, admin, conversation_id)
    existed = await sandbox_manager.reset_session(conversation_id)
    return {"conversation_id": conversation_id, "stopped": True, "was_running": existed}


@router.get("/conversations/{conversation_id}/files")
async def get_conversation_files(
    conversation_id: str,
    request: Request,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """返回当前会话的文件暂存区（持久化 7 天）与运行中沙箱工作区实时文件列表。"""
    _owned_conversation(db, admin, conversation_id)
    origin = public_origin_from_request(request)
    staged = rewrite_public_links(
        list_conversation_attachments(db, int(admin.id), conversation_id, limit=100),
        origin,
    )
    permissions = permissions_for_admin(db, admin)
    row = settings_row(db)
    can_use_sandbox = bool(
        row is not None
        and getattr(row, "allow_sandbox", False)
        and sandbox_manager.is_configured()
        and has_permission(permissions, "assistant:sandbox")
    )
    workspace = (
        await sandbox_manager.list_workspace(conversation_id)
        if can_use_sandbox
        else {"running": False, "container_id": "", "network_enabled": False, "files": []}
    )
    return {
        "conversation_id": conversation_id,
        "staged": staged,
        "workspace": workspace,
        "sandbox_configured": sandbox_manager.is_configured(),
        "can_use_sandbox": can_use_sandbox,
    }


@router.post("/conversations/{conversation_id}/sandbox/export")
async def export_conversation_sandbox_file(
    conversation_id: str,
    request: Request,
    payload: dict | None = None,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """直接将本会话沙箱工作区中的任意文件导出到会话暂存区，返回签名下载链接。"""
    _owned_conversation(db, admin, conversation_id)
    body = payload or {}
    path = str(body.get("path") or "").strip()
    filename = str(body.get("filename") or "").strip()
    if not path:
        raise _error("请提供要导出的沙箱文件路径", status_code=422)
    try:
        exported = await sandbox_manager.export_file(
            get_session_factory(),
            conversation_id=conversation_id,
            admin_id=int(admin.id),
            path=path,
            filename=filename,
        )
    except SandboxError as error:
        raise _error(str(error), status_code=400) from error
    return rewrite_public_links(exported, public_origin_from_request(request))


@asset_router.get("/files/{attachment_id}")
def serve_signed_attachment(
    attachment_id: str,
    token: str = Query(default=""),
    download: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """通过 HMAC 签名令牌提供助手暂存文件预览或强制下载（不依赖 Authorization 请求头）。"""
    if not verify_attachment_token(attachment_id, token):
        raise HTTPException(
            status_code=401,
            detail={"error": {"type": "authentication_error", "message": "无效或已过期的文件访问令牌"}},
        )
    row = db.get(AssistantAttachment, attachment_id)
    if row is None or row.expires_at <= utcnow():
        raise HTTPException(
            status_code=404,
            detail={"error": {"type": "not_found", "message": "暂存文件不存在或已过期"}},
        )
    path = resolve_attachment_local_path(db, row)
    if path is None or not path.is_file():
        raise HTTPException(
            status_code=410,
            detail={"error": {"type": "gone", "message": "暂存文件内容已不可用"}},
        )
    media_type = row.content_type or "application/octet-stream"
    if download:
        return FileResponse(
            path,
            media_type=media_type,
            filename=row.filename,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )
    encoded_name = quote(row.filename)
    return FileResponse(
        path,
        media_type=media_type,
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{encoded_name}",
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/suggestions")
async def get_assistant_suggestions(admin: Admin = Depends(get_current_admin)):
    """按最近会话生成快捷建议；无历史或生成失败时返回默认建议。"""

    session = get_session_factory()()
    try:
        runtime, _permissions, _error_msg = await _prepare_turn(int(admin.id))
        try:
            items, source = await asyncio.wait_for(
                build_suggestions(session, int(admin.id), runtime), timeout=30
            )
        except TimeoutError:
            items, source = DEFAULT_SUGGESTIONS, "default"
        return {"items": items, "source": source}
    finally:
        session.close()


@router.get("/tools")
def get_assistant_tools(
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    permissions = permissions_for_admin(db, admin)
    row = settings_row(db)
    sandbox_enabled = bool(
        row is not None
        and getattr(row, "allow_sandbox", False)
        and sandbox_manager.is_configured()
        and has_permission(permissions, "assistant:sandbox")
    )
    return {
        "items": [
            {
                "name": item["function"]["name"],
                "description": item["function"].get("description", ""),
            }
            for item in build_tool_defs(sandbox_enabled=sandbox_enabled)
        ],
        "pages": page_directory(permissions),
    }


@router.post("/attachments", status_code=201)
async def upload_attachment(
    file: UploadFile = File(...),
    conversation_id: str | None = Form(default=None),
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    conv_id = (conversation_id or "").strip() or None
    if conv_id is not None:
        _owned_conversation(db, admin, conv_id)
    cleanup_expired_attachments(db, limit=32)
    try:
        row = await save_uploaded_attachment(
            db,
            admin_id=int(admin.id),
            conversation_id=conv_id,
            filename=file.filename,
            content_type=file.content_type,
            chunks_iter=_upload_chunks(file),
        )
        db.commit()
        return attachment_payload(row)
    except ValueError as error:
        db.rollback()
        raise _error(str(error), status_code=422) from error
    finally:
        await file.close()


@router.get("/attachments/{attachment_id}")
def download_attachment(
    attachment_id: str,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    row = get_owned_attachment(db, int(admin.id), attachment_id)
    if row is None:
        raise HTTPException(404, detail={"error": {"type": "not_found", "message": "附件不存在或已过期"}})
    path = resolve_attachment_local_path(db, row)
    if path is None or not path.is_file():
        raise HTTPException(404, detail={"error": {"type": "not_found", "message": "附件文件不可用"}})
    return FileResponse(
        path,
        media_type=row.content_type or "application/octet-stream",
        filename=row.filename,
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.delete("/attachments/{attachment_id}", status_code=204)
def remove_attachment(
    attachment_id: str,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    deleted = delete_owned_attachment(db, int(admin.id), attachment_id)
    if not deleted:
        raise HTTPException(404, detail={"error": {"type": "not_found", "message": "附件不存在"}})
    db.commit()
    return Response(status_code=204)


@router.get("/conversations")
def get_conversations(
    limit: int = 50,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    running_ids = run_manager.running_conversation_ids(int(admin.id))
    items = list_conversations(db, admin.id, limit=limit)
    for item in items:
        item["running"] = item["id"] in running_ids
    return {"items": items}


@router.post("/conversations", status_code=201)
def post_conversation(
    payload: dict | None = None,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    body = payload or {}
    title = str(body.get("title") or "").strip() or None
    raw_mode = str(body.get("execution_mode") or "").strip()
    try:
        row = create_conversation(db, admin.id, title=title, execution_mode=raw_mode)
        db.commit()
    except ValueError as error:
        db.rollback()
        raise _error(str(error)) from error
    settings = settings_row(db, create=False)
    return {
        "id": row.id,
        "title": row.title,
        "execution_mode": effective_execution_mode(row, settings),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _owned_conversation(db: Session, admin: Admin, conversation_id: str):
    row = get_conversation(db, admin.id, conversation_id)
    if row is None:
        raise HTTPException(404, detail={"error": {"type": "not_found", "message": "会话不存在"}})
    return row


@router.get("/conversations/{conversation_id}")
def get_conversation_detail(
    conversation_id: str,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    row = _owned_conversation(db, admin, conversation_id)
    active_run = run_manager.active_info(conversation_id, int(admin.id))
    return conversation_payload(db, row, active_run=active_run)


@router.patch("/conversations/{conversation_id}")
def patch_conversation(
    conversation_id: str,
    payload: dict | None = None,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    body = payload or {}
    row = _owned_conversation(db, admin, conversation_id)
    try:
        if "title" in body and body.get("title") is not None:
            rename_conversation(db, row, str(body.get("title") or ""))
        if "preset_id" in body:
            preset_id = str(body.get("preset_id") or "").strip()
            if not preset_id or preset_id == "default":
                update_conversation_model(db, row, account_id=None, model="")
            else:
                presets = public_model_presets(db)
                chosen = next((item for item in presets if item["id"] == preset_id), None)
                if chosen is None:
                    raise ValueError("所选模型预设不存在或已停用")
                update_conversation_model(
                    db, row, account_id=int(chosen["account_id"]), model=str(chosen["model"])
                )
        elif "override_account_id" in body or "override_model" in body:
            raw_acc = body.get("override_account_id")
            model_name = str(body.get("override_model") or "").strip()
            if not raw_acc or not model_name:
                update_conversation_model(db, row, account_id=None, model="")
            else:
                acc_id = int(raw_acc)
                account = db.get(UpstreamAccount, acc_id)
                if account is None or account.status != "active":
                    raise ValueError("所选模型账号不可用")
                update_conversation_model(db, row, account_id=acc_id, model=model_name)
        if "execution_mode" in body and body.get("execution_mode") is not None:
            update_conversation_mode(db, row, str(body.get("execution_mode") or ""))
        if "enabled_skills" in body:
            raw_skills = body.get("enabled_skills")
            if not isinstance(raw_skills, list):
                raise ValueError("enabled_skills 必须是数组")
            slugs = [str(s).strip() for s in raw_skills if isinstance(s, str) and str(s).strip()]
            if slugs:
                perms = permissions_for_admin(db, admin)
                if not has_permission(perms, "skills:view"):
                    raise HTTPException(
                        403,
                        detail={"error": {"type": "permission_error", "message": "当前账号没有 skills:view 权限"}},
                    )
            update_conversation_skills(db, row, slugs)
        db.commit()
    except ValueError as error:
        db.rollback()
        raise _error(str(error)) from error
    settings = settings_row(db, create=False)
    return {
        "id": row.id,
        "title": row.title,
        "override_account_id": getattr(row, "override_account_id", None),
        "override_model": getattr(row, "override_model", "") or "",
        "execution_mode": effective_execution_mode(row, settings),
        "enabled_skills": parse_enabled_skills(getattr(row, "enabled_skills_json", "[]")),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.post("/conversations/{conversation_id}/compact")
async def compact_conversation(
    conversation_id: str,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """手动压缩当前会话的早期上下文为结构化摘要，释放模型上下文窗口。"""
    row = _owned_conversation(db, admin, conversation_id)
    if run_manager.is_running(conversation_id, int(admin.id)):
        raise HTTPException(
            status_code=409,
            detail={"error": {"type": "run_in_progress", "message": "该会话正在执行中，请稍后再压缩"}},
        )
    override_account_id = getattr(row, "override_account_id", None)
    override_model = getattr(row, "override_model", "") or ""
    runtime, _permissions, _err = await _prepare_turn(
        int(admin.id),
        override_account_id=override_account_id,
        override_model=override_model,
    )
    result = await compact_conversation_history(
        db,
        conversation=row,
        runtime=runtime,
        force=True,
    )
    db.commit()
    detail = conversation_payload(db, row, active_run=None)
    return {
        "compacted": bool(result.get("compacted")),
        "reason": result.get("reason") or "",
        "compacted_messages": int(result.get("compacted_messages") or 0),
        "context": detail["context"],
    }


@router.delete("/conversations/{conversation_id}", status_code=204)
async def remove_conversation(
    conversation_id: str,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    row = _owned_conversation(db, admin, conversation_id)
    await run_manager.cancel_run(conversation_id, int(admin.id))
    await sandbox_manager.reset_session(conversation_id)
    delete_conversation(db, row)
    db.commit()


@router.get("/conversations/{conversation_id}/stream")
async def stream_active_run(
    conversation_id: str,
    after_seq: int = Query(default=0, ge=0),
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """刷新/重连后订阅当前会话正在执行的后台任务，回放缓冲事件并续接实时流。"""
    _owned_conversation(db, admin, conversation_id)
    run = run_manager.get_run(conversation_id, int(admin.id))
    if run is None:
        async def idle_stream():
            yield _sse("idle", {"conversation_id": conversation_id, "running": False})

        return StreamingResponse(idle_stream(), media_type="text/event-stream", headers=SSE_HEADERS)

    async def stream():
        async for chunk in _with_heartbeat_seq(run_manager.subscribe(run, after_seq=after_seq)):
            yield chunk

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/conversations/{conversation_id}/cancel")
async def cancel_active_run(
    conversation_id: str,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    _owned_conversation(db, admin, conversation_id)
    cancelled = await run_manager.cancel_run(conversation_id, int(admin.id))
    return {"conversation_id": conversation_id, "cancelled": cancelled}


def _start_background_turn(
    *,
    admin_id: int,
    admin_name: str,
    conversation_id: str,
    user_text: str | None,
    page_context: dict[str, Any] | None,
    token: str,
    app,
    continuation: bool,
    public_origin: str,
    attachment_ids: list[str] | None = None,
    skills: list[str] | None = None,
    prelude: list[tuple[str, dict[str, Any]]] | None = None,
):
    def _factory(cancel_event: asyncio.Event):
        async def _is_cancelled() -> bool:
            return cancel_event.is_set()

        return run_turn(
            admin_id=admin_id,
            admin_name=admin_name,
            conversation_id=conversation_id,
            user_text=user_text,
            page=page_context,
            is_disconnected=_is_cancelled,
            token=token,
            app=app,
            continuation=continuation,
            public_origin=public_origin,
            attachment_ids=attachment_ids,
            skills=skills,
        )

    try:
        return run_manager.start_run(
            conversation_id=conversation_id,
            admin_id=admin_id,
            factory=_factory,
            prelude=prelude,
        )
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail={"error": {"type": "run_in_progress", "message": str(error)}},
        ) from error


@router.post("/conversations/{conversation_id}/messages")
async def post_message(
    conversation_id: str,
    request: Request,
    payload: dict | None = None,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    body = payload or {}
    content = str(body.get("content") or "").strip()
    raw_attachments = body.get("attachment_ids")
    attachment_ids = (
        [str(item).strip() for item in raw_attachments if str(item).strip()][:8]
        if isinstance(raw_attachments, list)
        else []
    )
    raw_skills = body.get("skills")
    skills = (
        [str(item).strip() for item in raw_skills if str(item).strip()][:5]
        if isinstance(raw_skills, list)
        else []
    )
    if not content and not attachment_ids:
        raise _error("消息不能为空")
    if len(content) > 8000:
        raise _error("消息不能超过 8000 个字符")
    conv_row = _owned_conversation(db, admin, conversation_id)
    if "execution_mode" in body and body.get("execution_mode"):
        try:
            update_conversation_mode(db, conv_row, str(body.get("execution_mode") or ""))
            db.commit()
        except ValueError as error:
            db.rollback()
            raise _error(str(error)) from error
    if pending_approval(db, conversation_id) is not None:
        raise HTTPException(
            status_code=409,
            detail={"error": {"type": "approval_pending", "message": "请先处理当前待审批操作"}},
        )
    settings = settings_payload(db)
    if not settings.get("configured"):
        raise HTTPException(
            status_code=409,
            detail={"error": {"type": "not_configured", "message": "助手尚未配置可用的对话模型"}},
        )
    page = body.get("page")
    page_context = page if isinstance(page, dict) else None
    admin_id = int(admin.id)
    admin_name = str(admin.username)
    token = _request_token(request)
    public_origin = public_origin_from_request(request)

    run = _start_background_turn(
        admin_id=admin_id,
        admin_name=admin_name,
        conversation_id=conversation_id,
        user_text=content,
        page_context=page_context,
        token=token,
        app=request.app,
        continuation=False,
        public_origin=public_origin,
        attachment_ids=attachment_ids,
        skills=skills,
    )

    async def stream():
        async for chunk in _with_heartbeat_seq(run_manager.subscribe(run, after_seq=0)):
            yield chunk

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/conversations/{conversation_id}/regenerate")
async def regenerate_message(
    conversation_id: str,
    request: Request,
    payload: dict | None = None,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """重新生成指定助手回复，或编辑指定用户消息后重发。"""
    body = payload or {}
    _owned_conversation(db, admin, conversation_id)
    if run_manager.is_running(conversation_id, int(admin.id)):
        raise HTTPException(
            status_code=409,
            detail={"error": {"type": "run_in_progress", "message": "该会话正在执行中，请先停止"}},
        )
    settings = settings_payload(db)
    if not settings.get("configured"):
        raise HTTPException(
            status_code=409,
            detail={"error": {"type": "not_configured", "message": "助手尚未配置可用的对话模型"}},
        )
    raw_mid = body.get("message_id")
    try:
        message_id = int(raw_mid)
    except (TypeError, ValueError) as error:
        raise _error("message_id 必须是整数") from error
    target = db.get(AssistantMessage, message_id)
    if target is None or target.conversation_id != conversation_id:
        raise HTTPException(404, detail={"error": {"type": "not_found", "message": "消息不存在"}})

    edited_content = body.get("content")
    if target.role == "user":
        new_text = str(edited_content if edited_content is not None else target.content).strip()
        if not new_text:
            raise _error("消息不能为空")
        truncate_messages_from(db, conversation_id, message_id)
        db.commit()
        continuation = False
        user_text: str | None = new_text
    else:
        truncate_messages_from(db, conversation_id, message_id)
        db.commit()
        continuation = True
        user_text = None

    page = body.get("page")
    page_context = page if isinstance(page, dict) else None
    run = _start_background_turn(
        admin_id=int(admin.id),
        admin_name=str(admin.username),
        conversation_id=conversation_id,
        user_text=user_text,
        page_context=page_context,
        token=_request_token(request),
        app=request.app,
        continuation=continuation,
        public_origin=public_origin_from_request(request),
    )

    async def stream():
        async for chunk in _with_heartbeat_seq(run_manager.subscribe(run, after_seq=0)):
            yield chunk

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


async def _execute_single_approval(
    *,
    approval_id: str,
    decision: str,
    admin: Admin,
    token: str,
    app,
    public_origin: str,
) -> tuple[str, dict[str, Any], list[str]]:
    """执行单条审批（已通过 claim_approval），返回 (conversation_id, tool_result_payload, invalidate_keys)。"""
    session = get_session_factory()()
    started = time.perf_counter()
    ok = False
    result_payload: object = None
    error_message = ""
    latency_ms = 0
    invalidate_keys: list[str] = []
    conversation_id = ""
    tool_call_id = ""
    tool_name = "api_call"
    api_id = ""
    method = ""
    path = ""
    summary = ""
    reason = ""
    try:
        approval_row = session.get(AssistantApproval, approval_id)
        if approval_row is None:
            raise RuntimeError("审批记录不存在")
        conversation_id = approval_row.conversation_id
        tool_call_id = approval_row.tool_call_id
        api_id = approval_row.api_id
        if api_id == "SANDBOX exec":
            tool_name = "sandbox_exec"
        elif api_id.startswith("MCP "):
            tool_name = "mcp_call"
        else:
            tool_name = "api_call"
        method = approval_row.method
        path = approval_row.path
        summary = approval_row.summary
        reason = approval_row.reason
        path_params = json.loads(approval_row.path_params_json or "{}")
        query = json.loads(approval_row.query_json or "{}")
        request_body = json.loads(approval_row.body_json) if approval_row.body_json else None

        if decision == "reject":
            error_message = "用户拒绝执行"
            tool_content = json.dumps(
                {"error": error_message, "code": "user_rejected"}, ensure_ascii=False
            )
            mark_approval(session, approval_row, status="rejected", error=error_message)
        else:
            if tool_name == "sandbox_exec":
                perms = permissions_for_admin(session, admin)
                row_cfg = settings_row(session)
                allow_sandbox = bool(getattr(row_cfg, "allow_sandbox", False)) if row_cfg else False
                allow_network = bool(getattr(row_cfg, "sandbox_allow_network", False)) if row_cfg else False
                conv_row = get_conversation(session, int(admin.id), conversation_id)
                allowed_slugs = set(
                    parse_enabled_skills(getattr(conv_row, "enabled_skills_json", "[]"))
                ) if conv_row else set()
                if not has_permission(perms, "assistant:sandbox"):
                    ok = False
                    error_message = "当前账号没有 assistant:sandbox 权限"
                    tool_content = json.dumps({"error": error_message}, ensure_ascii=False)
                elif not allow_sandbox or not sandbox_manager.is_configured():
                    ok = False
                    error_message = "沙箱终端未启用或未配置"
                    tool_content = json.dumps({"error": error_message}, ensure_ascii=False)
                else:
                    req_dict = request_body if isinstance(request_body, dict) else {}
                    cmd_str = str(req_dict.get("command") or "").strip()
                    wd_str = str(req_dict.get("workdir") or SANDBOX_DEFAULT_WORKDIR).strip()
                    timeout_val = int(req_dict.get("timeout_seconds") or 60)
                    try:
                        res = await sandbox_manager.exec_command(
                            get_session_factory(),
                            conversation_id=conversation_id,
                            admin_id=int(admin.id),
                            command=cmd_str,
                            workdir=wd_str,
                            timeout_seconds=timeout_val,
                            allow_network=allow_network,
                            allowed_skill_slugs=allowed_slugs,
                        )
                        result_payload = res
                        exit_code = int(res.get("exit_code") or 0)
                        timed_out = bool(res.get("timed_out"))
                        ok = exit_code == 0 and not timed_out
                        error_message = (
                            "命令执行超时"
                            if timed_out
                            else ("" if exit_code == 0 else f"退出码 {exit_code}")
                        )
                        tool_content = llm_result(
                            res,
                            admin_id=int(admin.id),
                            conversation_id=conversation_id,
                            tool_name="sandbox_exec",
                        )
                    except SandboxError as error:
                        ok = False
                        result_payload = None
                        error_message = str(error)
                        tool_content = json.dumps({"error": error_message}, ensure_ascii=False)
                latency_ms = int((time.perf_counter() - started) * 1000)
                mark_approval(
                    session,
                    approval_row,
                    status="executed" if ok else "failed",
                    result=result_payload,
                    error=error_message,
                )
            elif tool_name == "mcp_call":
                mcp_tool_name = api_id[4:].strip()
                try:
                    result_payload = await invoke_for_admin(
                        session,
                        admin=admin,
                        tool_name=mcp_tool_name,
                        payload=request_body if isinstance(request_body, dict) else {},
                        conversation_id=conversation_id,
                    )
                    result_payload = rewrite_public_links(result_payload, public_origin)
                    ok = True
                    error_message = ""
                    tool_content = llm_result(
                        result_payload,
                        admin_id=int(admin.id),
                        conversation_id=conversation_id,
                        tool_name=mcp_tool_name,
                        untrusted=mcp_tool_name.startswith("ext_"),
                    )
                    cap_id = path.split("/")[3] if len(path.split("/")) > 3 else ""
                    invalidate_keys = invalidate_keys_for_mcp(cap_id)
                except CapabilityError as error:
                    ok = False
                    result_payload = None
                    error_message = error.message
                    tool_content = json.dumps({"error": error_message}, ensure_ascii=False)
                latency_ms = int((time.perf_counter() - started) * 1000)
                mark_approval(
                    session,
                    approval_row,
                    status="executed" if ok else "failed",
                    result=result_payload,
                    error=error_message,
                )
            else:
                operation = get_operation(app, api_id)
                if operation is None:
                    error_message = "接口不存在或已下线"
                    tool_content = json.dumps({"error": error_message}, ensure_ascii=False)
                    mark_approval(session, approval_row, status="failed", error=error_message)
                elif not operation.supported:
                    error_message = "该接口需要文件或表单上传，请在对应页面操作"
                    tool_content = json.dumps({"error": error_message}, ensure_ascii=False)
                    mark_approval(session, approval_row, status="failed", error=error_message)
                else:
                    multipart_file = None
                    try:
                        multipart_file = load_multipart_attachment(
                            admin_id=int(admin.id), operation=operation, body=request_body
                        )
                    except ValueError as err:
                        ok = False
                        error_message = str(err)
                        tool_content = json.dumps({"error": error_message}, ensure_ascii=False)
                        mark_approval(session, approval_row, status="failed", error=error_message)
                    else:
                        outcome = await execute_api(
                            app,
                            token,
                            operation,
                            path_params=path_params,
                            query=query,
                            body=request_body,
                            multipart_file=multipart_file,
                            timeout_seconds=120.0,
                        )
                        ok = bool(outcome.get("ok"))
                        result_payload = rewrite_public_links(outcome.get("data"), public_origin) if ok else None
                        error_message = str(outcome.get("error") or "")
                        latency_ms = int((time.perf_counter() - started) * 1000)
                        tool_content = (
                            llm_result(
                                result_payload,
                                admin_id=int(admin.id),
                                conversation_id=conversation_id,
                                tool_name=api_id,
                            )
                            if ok
                            else json.dumps({"error": error_message or "执行失败"}, ensure_ascii=False)
                        )
                        if ok:
                            invalidate_keys = invalidate_keys_for_path(operation.path)
                        mark_approval(
                            session,
                            approval_row,
                            status="executed" if ok else "failed",
                            result=result_payload,
                            error=error_message,
                        )
        append_message(
            session,
            conversation_id,
            "tool",
            tool_content,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            meta={
                "ok": ok,
                "result": result_payload,
                "summary": summary if ok else (error_message or "执行失败"),
                "error": error_message,
                "latency_ms": latency_ms,
                "kind": "approval",
            },
        )
        session.commit()
    except Exception as error:  # noqa: BLE001
        session.rollback()
        ok = False
        result_payload = None
        error_message = f"审批执行失败：{error}"
        try:
            fallback = get_session_factory()()
            try:
                approval_row = fallback.get(AssistantApproval, approval_id)
                if approval_row is not None:
                    conversation_id = approval_row.conversation_id
                    tool_call_id = approval_row.tool_call_id
                    mark_approval(fallback, approval_row, status="failed", error=error_message)
                if conversation_id:
                    append_message(
                        fallback,
                        conversation_id,
                        "tool",
                        json.dumps({"error": error_message}, ensure_ascii=False),
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        meta={"ok": False, "result": None, "summary": error_message, "error": error_message, "latency_ms": 0},
                    )
                fallback.commit()
            finally:
                fallback.close()
        except Exception:  # noqa: BLE001
            pass
    finally:
        session.close()

    tool_result_payload = {
        "id": tool_call_id,
        "name": tool_name,
        "ok": ok,
        "summary": summary if ok else (error_message or "执行失败"),
        "result": result_payload,
        "error": error_message,
        "latency_ms": latency_ms,
        "kind": "approval",
        "api_id": api_id,
        "method": method,
        "path": path,
        "reason": reason,
    }
    return conversation_id, tool_result_payload, invalidate_keys


@router.post("/approvals/{approval_id}/decision")
async def decide_approval(
    approval_id: str,
    request: Request,
    payload: dict | None = None,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    body = payload or {}
    decision = str(body.get("decision") or "").strip()
    if decision not in {"approve", "reject"}:
        raise _error("decision 必须是 approve 或 reject")
    row = get_approval(db, admin.id, approval_id)
    if row is None:
        raise HTTPException(404, detail={"error": {"type": "not_found", "message": "审批不存在"}})
    if row.status != "pending":
        raise HTTPException(
            status_code=409,
            detail={"error": {"type": "approval_done", "message": "该操作已经处理过"}},
        )
    conversation = get_conversation(db, admin.id, row.conversation_id)
    if conversation is None:
        raise HTTPException(404, detail={"error": {"type": "not_found", "message": "会话不存在"}})
    if not claim_approval(db, row, decision):
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={"error": {"type": "approval_done", "message": "该操作已经处理过"}},
        )
    db.commit()

    page = body.get("page")
    page_context = page if isinstance(page, dict) else None
    token = _request_token(request)
    app = request.app
    public_origin = public_origin_from_request(request)

    conversation_id, tool_result_payload, invalidate_keys = await _execute_single_approval(
        approval_id=approval_id,
        decision=decision,
        admin=admin,
        token=token,
        app=app,
        public_origin=public_origin,
    )

    prelude: list[tuple[str, dict[str, Any]]] = [("tool_result", tool_result_payload)]
    if invalidate_keys:
        prelude.append(("invalidate", {"keys": invalidate_keys}))

    # 若同一会话还有其他待审批项（批量审批场景），先等待其余项处理完毕再继续模型对话
    check_session = get_session_factory()()
    try:
        remaining = pending_approvals(check_session, conversation_id)
    finally:
        check_session.close()

    if remaining:
        async def partial_events():
            for ev_name, ev_data in prelude:
                yield ev_name, ev_data
            yield "done", {
                "conversation_id": conversation_id,
                "message_id": None,
                "awaiting_approval": True,
            }

        return StreamingResponse(_with_heartbeat(partial_events()), media_type="text/event-stream", headers=SSE_HEADERS)

    run = _start_background_turn(
        admin_id=int(admin.id),
        admin_name=str(admin.username),
        conversation_id=conversation_id,
        user_text=None,
        page_context=page_context,
        token=token,
        app=app,
        continuation=True,
        public_origin=public_origin,
        prelude=prelude,
    )

    async def stream():
        async for chunk in _with_heartbeat_seq(run_manager.subscribe(run, after_seq=0)):
            yield chunk

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/approvals/batch-decision")
async def decide_approvals_batch(
    request: Request,
    payload: dict | None = None,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """批量审批同一会话的多个待确认操作，全部执行完毕后自动续跑对话。"""
    body = payload or {}
    conversation_id = str(body.get("conversation_id") or "").strip()
    raw_decisions = body.get("decisions")
    if not conversation_id or not isinstance(raw_decisions, list) or not raw_decisions:
        raise _error("请提供 conversation_id 和 decisions")
    _owned_conversation(db, admin, conversation_id)

    claimed: list[tuple[str, str]] = []
    for item in raw_decisions:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("approval_id") or "").strip()
        dec = str(item.get("decision") or "").strip()
        if not aid or dec not in {"approve", "reject"}:
            raise _error("每项审批必须提供合法的 approval_id 和 decision")
        row = get_approval(db, admin.id, aid)
        if row is None or row.conversation_id != conversation_id or row.status != "pending":
            continue
        if claim_approval(db, row, dec):
            claimed.append((aid, dec))
    db.commit()
    if not claimed:
        raise HTTPException(
            status_code=409,
            detail={"error": {"type": "approval_done", "message": "没有待处理的审批操作"}},
        )

    page = body.get("page")
    page_context = page if isinstance(page, dict) else None
    token = _request_token(request)
    app = request.app
    public_origin = public_origin_from_request(request)

    prelude: list[tuple[str, dict[str, Any]]] = []
    all_invalidates: list[str] = []
    for aid, dec in claimed:
        _cid, result_item, inv_keys = await _execute_single_approval(
            approval_id=aid,
            decision=dec,
            admin=admin,
            token=token,
            app=app,
            public_origin=public_origin,
        )
        prelude.append(("tool_result", result_item))
        for k in inv_keys:
            if k not in all_invalidates:
                all_invalidates.append(k)
    if all_invalidates:
        prelude.append(("invalidate", {"keys": all_invalidates}))

    run = _start_background_turn(
        admin_id=int(admin.id),
        admin_name=str(admin.username),
        conversation_id=conversation_id,
        user_text=None,
        page_context=page_context,
        token=token,
        app=app,
        continuation=True,
        public_origin=public_origin,
        prelude=prelude,
    )

    async def stream():
        async for chunk in _with_heartbeat_seq(run_manager.subscribe(run, after_seq=0)):
            yield chunk

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/approvals/{approval_id}")
def get_approval_detail(
    approval_id: str,
    admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    row = get_approval(db, admin.id, approval_id)
    if row is None:
        raise HTTPException(404, detail={"error": {"type": "not_found", "message": "审批不存在"}})
    return approval_payload(row)
