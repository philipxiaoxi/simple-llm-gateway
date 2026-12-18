"""内置 AI 助手的统一附件与产物接力存储。

支持三类用途：
1. 用户在聊天窗口上传/粘贴文件（图片、音频、视频、文档、压缩包等），流式落盘并返回 attachment_id；
2. 图片附件可在支持视觉的模型中直接以多模态 image_url 发送给 LLM；
3. 调用外部 SDK 工具、DeepSeek OCR/ASR、文档解析、知识库入库或 multipart 接口时，直接传 attachment_id，
   由后端零 Base64 转绑为对应文件输入；工具产出的外部 SDK Artifact 也会自动登记，支持跨工具接力。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.config import get_settings
from app.info.tokens import make_token, media_id_from_token
from app.models import AssistantAttachment, ExternalMcpArtifact, ExternalMcpInputFile
from app.services import external_mcp_artifacts as ext_files

ATTACHMENT_TTL = timedelta(days=7)
ATTACHMENT_TOKEN_TTL_SECONDS = 7 * 86400
_ATTACHMENT_TOKEN_PREFIX = "assistant_att:"
MAX_VISION_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_MIME_PREFIX = "image/"


def signed_attachment_url(attachment_id: str, *, download: bool = False) -> str:
    """生成免 Authorization 头的 HMAC 签名直链（适配浏览器 <img>/<audio>/<video> 与直接下载）。"""
    token = make_token(f"{_ATTACHMENT_TOKEN_PREFIX}{attachment_id}", ttl_seconds=ATTACHMENT_TOKEN_TTL_SECONDS)
    suffix = "&download=1" if download else ""
    return f"/api/admin/assistant/files/{attachment_id}?token={token}{suffix}"


def verify_attachment_token(attachment_id: str, token: str) -> bool:
    return media_id_from_token(token) == f"{_ATTACHMENT_TOKEN_PREFIX}{attachment_id}"


def attachments_dir() -> Path:
    return get_settings().data_dir / "assistant_attachments"


def attachment_file_path(attachment_id: str, *, partial: bool = False) -> Path:
    return attachments_dir() / (attachment_id + (".part" if partial else ""))


def _stamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC).isoformat()
    return value.isoformat()


def _parse_meta(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def attachment_payload(row: AssistantAttachment) -> dict[str, Any]:
    meta = _parse_meta(row.meta_json)
    custom_url = str(meta.get("download_url") or "").strip()
    inline_url = custom_url or signed_attachment_url(row.id, download=False)
    force_download_url = custom_url or signed_attachment_url(row.id, download=True)
    return {
        "id": row.id,
        "conversation_id": row.conversation_id,
        "filename": row.filename,
        "content_type": row.content_type,
        "size_bytes": int(row.size_bytes or 0),
        "size_label": ext_files.format_size_label(int(row.size_bytes or 0)),
        "source": row.source,
        "is_image": row.content_type.startswith(IMAGE_MIME_PREFIX),
        "sandbox_path": str(meta.get("sandbox_path") or ""),
        "download_url": inline_url,
        "force_download_url": force_download_url,
        "expires_at": _stamp(row.expires_at),
        "created_at": _stamp(row.created_at),
    }


def cleanup_expired_attachments(db: Session, *, limit: int = 128) -> int:
    now = utcnow()
    rows = db.scalars(
        select(AssistantAttachment)
        .where(AssistantAttachment.expires_at <= now)
        .limit(limit)
    ).all()
    removed = 0
    for row in rows:
        attachment_file_path(row.id).unlink(missing_ok=True)
        attachment_file_path(row.id, partial=True).unlink(missing_ok=True)
        db.delete(row)
        removed += 1
    return removed


async def save_uploaded_attachment(
    db: Session,
    *,
    admin_id: int,
    conversation_id: str | None,
    filename: str | None,
    content_type: str | None,
    chunks_iter,
    max_bytes: int | None = None,
) -> AssistantAttachment:
    limit = max_bytes if max_bytes is not None else ext_files.max_input_bytes()
    safe_name = ext_files.sanitize_filename(filename, fallback="attachment.bin")
    safe_mime = ext_files.normalize_content_type(content_type)
    attachment_id = secrets.token_hex(16)
    partial = attachment_file_path(attachment_id, partial=True)
    partial.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    written = 0
    stream = partial.open("wb")
    try:
        async for chunk in chunks_iter:
            if not chunk:
                continue
            written += len(chunk)
            if written > limit:
                raise ValueError(f"附件超过大小上限（{ext_files.format_size_label(limit)}）")
            hasher.update(chunk)
            await anyio.to_thread.run_sync(stream.write, chunk)
        await anyio.to_thread.run_sync(stream.close)
        if written == 0:
            raise ValueError("附件内容不能为空")
        final = attachment_file_path(attachment_id)
        partial.replace(final)
    except Exception:
        stream.close()
        partial.unlink(missing_ok=True)
        raise
    finally:
        stream.close()
        partial.unlink(missing_ok=True)

    now = utcnow()
    row = AssistantAttachment(
        id=attachment_id,
        admin_id=admin_id,
        conversation_id=conversation_id,
        filename=safe_name,
        content_type=safe_mime,
        size_bytes=written,
        sha256=hasher.hexdigest(),
        source="upload",
        meta_json="{}",
        expires_at=now + ATTACHMENT_TTL,
    )
    db.add(row)
    db.flush()
    return row


def get_owned_attachment(
    db: Session, admin_id: int, attachment_id: str
) -> AssistantAttachment | None:
    if not attachment_id or len(attachment_id) > 64:
        return None
    row = db.scalar(
        select(AssistantAttachment).where(
            AssistantAttachment.id == attachment_id,
            AssistantAttachment.admin_id == admin_id,
        )
    )
    if row is None or row.expires_at <= utcnow():
        return None
    return row


def resolve_attachment_local_path(db: Session, row: AssistantAttachment) -> Path | None:
    direct = attachment_file_path(row.id)
    if direct.is_file():
        return direct
    meta = _parse_meta(row.meta_json)
    ext_artifact_id = meta.get("external_artifact_id")
    if isinstance(ext_artifact_id, str) and ext_artifact_id:
        artifact = db.get(ExternalMcpArtifact, ext_artifact_id)
        if artifact is not None:
            blob = ext_files.artifact_blob_path(artifact)
            if blob.is_file():
                return blob
    local_path = meta.get("local_path")
    if isinstance(local_path, str) and local_path:
        candidate = Path(local_path)
        if candidate.is_file():
            return candidate
    return None


def bind_attachments_to_conversation(
    db: Session,
    *,
    admin_id: int,
    conversation_id: str,
    attachment_ids: list[str],
) -> list[AssistantAttachment]:
    bound: list[AssistantAttachment] = []
    seen: set[str] = set()
    for raw_id in attachment_ids:
        att_id = str(raw_id or "").strip()
        if not att_id or att_id in seen:
            continue
        seen.add(att_id)
        row = get_owned_attachment(db, admin_id, att_id)
        if row is None:
            continue
        if row.conversation_id is None:
            row.conversation_id = conversation_id
        elif row.conversation_id != conversation_id:
            continue
        bound.append(row)
    db.flush()
    return bound


def list_conversation_attachments(
    db: Session, admin_id: int, conversation_id: str, *, limit: int = 30
) -> list[dict[str, Any]]:
    now = utcnow()
    rows = db.scalars(
        select(AssistantAttachment)
        .where(
            AssistantAttachment.admin_id == admin_id,
            AssistantAttachment.conversation_id == conversation_id,
            AssistantAttachment.expires_at > now,
        )
        .order_by(AssistantAttachment.created_at.desc())
        .limit(max(1, min(limit, 100)))
    ).all()
    return [attachment_payload(row) for row in reversed(rows)]


def delete_owned_attachment(db: Session, admin_id: int, attachment_id: str) -> bool:
    row = db.scalar(
        select(AssistantAttachment).where(
            AssistantAttachment.id == attachment_id,
            AssistantAttachment.admin_id == admin_id,
        )
    )
    if row is None:
        return False
    attachment_file_path(row.id).unlink(missing_ok=True)
    attachment_file_path(row.id, partial=True).unlink(missing_ok=True)
    db.delete(row)
    db.flush()
    return True


def register_external_artifact_ref(
    db: Session,
    *,
    admin_id: int,
    conversation_id: str,
    artifact: dict[str, Any],
) -> dict[str, Any] | None:
    """将外部 SDK 返回的 Artifact 登记为当前会话可复用的附件引用，便于下游工具接力。"""
    artifact_id = str(artifact.get("artifact_id") or "").strip()
    if not artifact_id:
        return None
    existing = db.scalars(
        select(AssistantAttachment).where(
            AssistantAttachment.admin_id == admin_id,
            AssistantAttachment.conversation_id == conversation_id,
            AssistantAttachment.source == "artifact",
        )
    ).all()
    for row in existing:
        if _parse_meta(row.meta_json).get("external_artifact_id") == artifact_id:
            return attachment_payload(row)

    att_id = secrets.token_hex(16)
    now = utcnow()
    row = AssistantAttachment(
        id=att_id,
        admin_id=admin_id,
        conversation_id=conversation_id,
        filename=ext_files.sanitize_filename(str(artifact.get("filename") or "artifact.bin")),
        content_type=ext_files.normalize_content_type(str(artifact.get("content_type") or "")),
        size_bytes=int(artifact.get("size_bytes") or 0),
        sha256="",
        source="artifact",
        meta_json=json.dumps(
            {
                "external_artifact_id": artifact_id,
                "download_url": artifact.get("download_url") or "",
            },
            ensure_ascii=False,
        ),
        expires_at=now + ATTACHMENT_TTL,
    )
    db.add(row)
    db.flush()
    return attachment_payload(row)


def bind_attachment_as_external_input(
    db: Session,
    *,
    admin_id: int,
    attachment_id: str,
    service_id: str,
    mcp_key_id: int,
) -> str | None:
    """将助手会话附件绑定成外部 SDK 的 ExternalMcpInputFile，返回其 file_id。"""
    row = get_owned_attachment(db, admin_id, attachment_id)
    if row is None:
        return None
    src = resolve_attachment_local_path(db, row)
    if src is None or not src.is_file():
        return None
    size_bytes = src.stat().st_size
    if size_bytes <= 0 or size_bytes > ext_files.max_input_bytes():
        raise ValueError("附件大小不合法或超过外部服务上限")
    if ext_files.total_storage_used(db) + size_bytes > ext_files.storage_quota_bytes():
        raise ValueError("临时文件存储已达上限")

    file_id = secrets.token_hex(16)
    dest = ext_files.input_file_path(file_id)
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    input_row = ExternalMcpInputFile(
        id=file_id,
        service_id=service_id,
        mcp_key_id=mcp_key_id,
        call_id=None,
        filename=row.filename,
        content_type=row.content_type,
        size_bytes=size_bytes,
        expires_at=utcnow() + ext_files.INPUT_TTL,
    )
    db.add(input_row)
    db.flush()
    return file_id


def read_attachment_bytes(
    db: Session,
    *,
    admin_id: int,
    attachment_id: str,
    max_bytes: int = 32 * 1024 * 1024,
) -> tuple[str, str, bytes]:
    row = get_owned_attachment(db, admin_id, attachment_id)
    if row is None:
        raise ValueError(f"附件 {attachment_id} 不存在或已过期")
    src = resolve_attachment_local_path(db, row)
    if src is None or not src.is_file():
        raise ValueError(f"附件 {attachment_id} 文件内容不可用")
    size = src.stat().st_size
    if size > max_bytes:
        raise ValueError(f"附件 {row.filename} 超过处理大小上限（{ext_files.format_size_label(max_bytes)}）")
    return row.filename, row.content_type, src.read_bytes()


def attachment_vision_data_uri(
    db: Session, *, admin_id: int, attachment_id: str
) -> str | None:
    row = get_owned_attachment(db, admin_id, attachment_id)
    if row is None or not row.content_type.startswith(IMAGE_MIME_PREFIX):
        return None
    src = resolve_attachment_local_path(db, row)
    if src is None or not src.is_file():
        return None
    if src.stat().st_size > MAX_VISION_IMAGE_BYTES:
        return None
    encoded = base64.b64encode(src.read_bytes()).decode("ascii")
    return f"data:{row.content_type};base64,{encoded}"
