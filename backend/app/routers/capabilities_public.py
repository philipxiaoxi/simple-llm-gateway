from __future__ import annotations

import asyncio
import json
import re
import secrets
from datetime import timedelta
from typing import Any

import anyio
from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.capabilities import ensure_defaults, get_provider, invoke_capability, list_specs
from app.capabilities.base import CapabilityError
from app.capabilities.deepseek_asr import MAX_JSON_BYTES
from app.capabilities.deepseek_media import MEDIA_CAPABILITIES
from app.capabilities.docparse.errors import DocParseError
from app.capabilities.docparse.jobs import create_job, get_owned_job, job_payload, run_job
from app.capabilities.docparse.storage import markdown_path
from app.capabilities.pexafy import MAX_JSON as PEXAFY_MAX_JSON
from app.clock import utcnow
from app.db import get_db
from app.models import ExternalMcpInputFile
from app.schemas import KnowledgeSearchRequest, KnowledgeSearchResponse, McpCapabilityOut
from app.services import external_mcp
from app.services import external_mcp_artifacts as files
from app.services.external_mcp_artifacts import ArtifactResult
from app.services.mcp_auth import allowed_capability_ids, get_mcp_key_from_headers
from app.services.mcp_logs import begin_mcp_call

router = APIRouter(tags=["capabilities"])


def _error(status: int, error_type: str, message: str, diagnostics: list[dict] | None = None) -> JSONResponse:
    error: dict[str, Any] = {"type": error_type, "message": message}
    if diagnostics:
        error["diagnostics"] = diagnostics
    return JSONResponse(
        status_code=status,
        content={"error": error},
    )


def _mcp_key_dep(
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="x-api-key"),
):
    return get_mcp_key_from_headers(db, authorization, x_api_key)


def _spec_out(spec) -> McpCapabilityOut:
    return McpCapabilityOut(
        capability_id=spec.capability_id,
        name=spec.name,
        description=spec.description,
        version=spec.version,
        category=spec.category,
        status=spec.status,
        input_schema=spec.input_schema,
        admin_path=getattr(spec, "admin_path", "") or "",
        icon=getattr(spec, "icon", "") or "",
    )


@router.get("/v1/capabilities", response_model=list[McpCapabilityOut])
def list_capabilities(mcp_key=Depends(_mcp_key_dep), db: Session = Depends(get_db)):
    ensure_defaults()
    allowed = allowed_capability_ids(mcp_key)
    return [_spec_out(spec) for spec in list_specs(only_enabled=True) if spec.capability_id in allowed] + [
        McpCapabilityOut(**row) for row in external_mcp.catalog(db, allowed=allowed)
    ]


@router.get("/v1/capabilities/{capability_id}/models")
async def capability_models(
    capability_id: str,
    available_only: bool | None = Query(default=None),
    db: Session = Depends(get_db),
    mcp_key=Depends(_mcp_key_dep),
):
    """列出能力可用的模型与参数；生成类能力用它做「先查后调」。"""
    ensure_defaults()
    payload: dict[str, Any] = {} if available_only is None else {"available_only": available_only}
    try:
        return await invoke_capability(
            db,
            mcp_key=mcp_key,
            capability_id=capability_id,
            operation="models",
            payload=payload,
        )
    except CapabilityError as error:
        return _error(error.status_code, error.error_type, error.message, error.diagnostics)


def _coerce_form_value(raw: str, prop_schema: dict[str, Any] | None) -> Any:
    if not isinstance(prop_schema, dict):
        return raw
    kind = prop_schema.get("type")
    if kind == "string":
        return raw
    if kind == "boolean":
        lowered = raw.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
        raise CapabilityError("布尔参数格式无效", 422, "invalid_request")
    if kind == "integer":
        try:
            return int(raw.strip())
        except ValueError:
            raise CapabilityError("整数参数格式无效", 422, "invalid_request") from None
    if kind == "number":
        try:
            return float(raw.strip())
        except ValueError:
            raise CapabilityError("数值参数格式无效", 422, "invalid_request") from None
    if kind in {"array", "object"}:
        try:
            return json.loads(raw)
        except ValueError:
            raise CapabilityError("JSON 字段格式无效", 422, "invalid_request") from None
    return raw


def _commit_input_file(
    file_id: str,
    partial,
    *,
    service_id: str,
    mcp_key_id: int,
    call_id: str | None,
    filename: str,
    content_type: str,
    size_bytes: int,
    expires_at,
) -> dict[str, Any]:
    with external_mcp.write_session() as s:
        if files.total_storage_used(s) + size_bytes > files.storage_quota_bytes():
            raise CapabilityError("临时文件存储已达上限", 429, "artifact_storage_limit")
        final = files.input_file_path(file_id)
        final.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        partial.replace(final)
        row = ExternalMcpInputFile(
            id=file_id,
            service_id=service_id,
            mcp_key_id=mcp_key_id,
            call_id=call_id,
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            expires_at=expires_at,
        )
        s.add(row)
        return files.input_metadata(row)


async def _stream_upload_to_input(
    *,
    chunks_iter,
    max_bytes: int,
    service_id: str,
    mcp_key_id: int,
    call_id: str | None,
    filename: str,
    content_type: str,
    expires_at,
) -> dict[str, Any]:
    file_id = secrets.token_hex(16)
    partial = files.input_file_path(file_id, partial=True)
    partial.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = partial.open("wb")
    written = 0
    try:
        async for chunk in chunks_iter:
            if not chunk:
                continue
            written += len(chunk)
            if written > max_bytes:
                raise CapabilityError("上传文件超过大小上限", 413, "payload_too_large")
            await anyio.to_thread.run_sync(stream.write, chunk)
        await anyio.to_thread.run_sync(stream.close)
        if written == 0:
            raise CapabilityError("文件内容不能为空", 422, "invalid_request")
        return await asyncio.to_thread(
            _commit_input_file,
            file_id,
            partial,
            service_id=service_id,
            mcp_key_id=mcp_key_id,
            call_id=call_id,
            filename=filename,
            content_type=content_type,
            size_bytes=written,
            expires_at=expires_at,
        )
    finally:
        stream.close()
        partial.unlink(missing_ok=True)


async def _upload_file_chunks(upload: StarletteUploadFile):
    while chunk := await upload.read(64 * 1024):
        yield chunk


@router.post("/v1/capabilities/{capability_id}/input-files", status_code=201)
async def upload_external_input_file(
    capability_id: str,
    request: Request,
    filename: str | None = Query(default=None, max_length=256),
    x_filename: str | None = Header(default=None, alias="X-Filename", max_length=256),
    db: Session = Depends(get_db),
    mcp_key=Depends(_mcp_key_dep),
):
    """预上传外部 SDK 工具所需的二进制输入文件（视频/音频/文档等），返回 file_id。"""
    ensure_defaults()
    if not capability_id.startswith(external_mcp.PREFIX):
        return _error(404, "not_found", "仅外部 SDK 能力支持该文件上传接口")
    if capability_id not in allowed_capability_ids(mcp_key):
        return _error(403, "permission_error", "MCP Key 未授权该能力")
    mcp_key_id = mcp_key.id
    db.commit()
    try:
        service_id = await asyncio.to_thread(external_mcp.service_accepts_input_files, capability_id)
        max_bytes = files.max_input_bytes()
        ctype_header = request.headers.get("content-type", "")
        expires_at = utcnow() + files.INPUT_TTL
        if ctype_header.lower().startswith("multipart/form-data"):
            form = await request.form()
            uploads: list[tuple[str, StarletteUploadFile]] = [
                (key, val) for key, val in form.multi_items() if isinstance(val, StarletteUploadFile)
            ]
            try:
                chosen = next((val for key, val in uploads if key == "file"), None)
                if chosen is None and len(uploads) == 1:
                    chosen = uploads[0][1]
                if chosen is None:
                    raise CapabilityError("请在 multipart 表单中通过 file 字段上传文件", 422, "invalid_request")
                override_name = form.get("filename")
                override_ctype = form.get("content_type")
                resolved_name = files.sanitize_filename(
                    (override_name if isinstance(override_name, str) and override_name.strip() else None)
                    or filename
                    or x_filename
                    or chosen.filename
                )
                resolved_ctype = files.normalize_content_type(
                    (override_ctype if isinstance(override_ctype, str) and override_ctype.strip() else None)
                    or chosen.content_type
                )
                metadata = await _stream_upload_to_input(
                    chunks_iter=_upload_file_chunks(chosen),
                    max_bytes=max_bytes,
                    service_id=service_id,
                    mcp_key_id=mcp_key_id,
                    call_id=None,
                    filename=resolved_name,
                    content_type=resolved_ctype,
                    expires_at=expires_at,
                )
            finally:
                for _, item in uploads:
                    await item.close()
        else:
            resolved_name = files.sanitize_filename(filename or x_filename)
            resolved_ctype = files.normalize_content_type(ctype_header)
            metadata = await _stream_upload_to_input(
                chunks_iter=request.stream(),
                max_bytes=max_bytes,
                service_id=service_id,
                mcp_key_id=mcp_key_id,
                call_id=None,
                filename=resolved_name,
                content_type=resolved_ctype,
                expires_at=expires_at,
            )
        usage = await asyncio.to_thread(external_mcp.service_input_file_usage, service_id, metadata["file_id"])
        if usage:
            metadata = {**metadata, "usage": usage}
        return JSONResponse(metadata, status_code=201, headers={"Cache-Control": "no-store"})
    except CapabilityError as error:
        return _error(error.status_code, error.error_type, error.message, error.diagnostics)


@router.delete("/v1/capabilities/{capability_id}/input-files/{file_id}", status_code=204)
async def delete_external_input_file(
    capability_id: str,
    file_id: str,
    db: Session = Depends(get_db),
    mcp_key=Depends(_mcp_key_dep),
):
    ensure_defaults()
    if not capability_id.startswith(external_mcp.PREFIX):
        return _error(404, "not_found", "外部能力不存在")
    if capability_id not in allowed_capability_ids(mcp_key):
        return _error(403, "permission_error", "MCP Key 未授权该能力")
    if not re.fullmatch(files.ID_PATTERN, file_id):
        return _error(404, "not_found", "文件不存在")
    service_id = capability_id[len(external_mcp.PREFIX):]
    mcp_key_id = mcp_key.id
    db.commit()

    def _delete() -> bool:
        with external_mcp.write_session() as s:
            row = s.get(ExternalMcpInputFile, file_id)
            if row is None or row.service_id != service_id or row.mcp_key_id != mcp_key_id or row.call_id is not None:
                return False
            files.input_file_path(row.id).unlink(missing_ok=True)
            s.delete(row)
            return True

    deleted = await asyncio.to_thread(_delete)
    if not deleted:
        return _error(404, "not_found", "文件不存在或无权删除")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


async def _parse_external_multipart(
    request: Request,
    *,
    capability_id: str,
    operation: str,
    mcp_key_id: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    service_id, _revision, tool = await asyncio.to_thread(
        external_mcp.lookup_tool, capability_id, operation, require_online=True
    )
    specs_list = tool.get("input_files") or []
    if not specs_list:
        raise CapabilityError("该工具未声明文件输入，请使用 application/json 调用", 422, "invalid_request")
    specs = {spec["field"]: spec for spec in specs_list}
    props = (tool.get("input_schema") or {}).get("properties") or {}
    call_id = secrets.token_hex(16)
    expires_at = utcnow() + timedelta(seconds=tool["timeout_seconds"] + 60)
    form = await request.form()
    uploads: list[tuple[str, StarletteUploadFile]] = []
    scalar_fields: list[tuple[str, str]] = []
    for key, val in form.multi_items():
        if isinstance(val, StarletteUploadFile):
            uploads.append((key, val))
        else:
            scalar_fields.append((key, str(val)))
    prebound: list[dict[str, Any]] = []
    try:
        payload: dict[str, Any] = {}
        explicit_input_files: dict[str, Any] | None = None
        for key, raw in scalar_fields:
            if key == "arguments":
                if len(raw.encode()) > external_mcp.MAX_PAYLOAD:
                    raise CapabilityError("调用参数过大", 413, "payload_too_large")
                try:
                    parsed = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    raise CapabilityError("arguments 必须是合法 JSON 对象", 422, "invalid_request") from None
                if not isinstance(parsed, dict):
                    raise CapabilityError("arguments 必须是 JSON 对象", 422, "invalid_request")
                for k, v in parsed.items():
                    if k in payload:
                        raise CapabilityError(f"参数 {k} 重复提供", 422, "invalid_request")
                    payload[k] = v
            elif key == "input_files":
                if len(raw.encode()) > external_mcp.MAX_PAYLOAD:
                    raise CapabilityError("input_files 参数过大", 413, "payload_too_large")
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    raise CapabilityError("input_files 必须是合法 JSON 对象", 422, "invalid_request") from None
                if not isinstance(parsed, dict):
                    raise CapabilityError("input_files 必须是 JSON 对象", 422, "invalid_request")
                explicit_input_files = parsed
            else:
                if key in payload:
                    raise CapabilityError(f"参数 {key} 重复提供", 422, "invalid_request")
                payload[key] = _coerce_form_value(raw, props.get(key) if isinstance(props, dict) else None)
        if explicit_input_files is not None:
            payload["input_files"] = explicit_input_files

        global_max = files.max_input_bytes()
        per_field_counts: dict[str, int] = {}
        allowed_fields = list(specs.keys())
        uploaded_field_names = {field for field, _ in uploads}
        if len(uploads) > files.MAX_INPUT_FILES:
            raise CapabilityError(f"单次调用最多上传 {files.MAX_INPUT_FILES} 个文件", 422, "invalid_request")
        for field, upload in uploads:
            # For unambiguous single-file-field tools, accept generic "-F file=@..." as an alias.
            if field == "file" and field not in specs and len(specs_list) == 1 and specs_list[0]["field"] not in uploaded_field_names:
                field = specs_list[0]["field"]
            if field not in specs:
                raise CapabilityError(
                    f"未知文件字段: {field}；允许字段: {json.dumps(allowed_fields, ensure_ascii=False)}",
                    422,
                    "invalid_request",
                )
            spec = specs[field]
            per_field_counts[field] = per_field_counts.get(field, 0) + 1
            if not spec.get("multiple") and per_field_counts[field] > 1:
                raise CapabilityError(f"文件字段 {field} 仅支持单个文件", 422, "invalid_request")
            ctype = files.normalize_content_type(upload.content_type)
            if not files.mime_matches(ctype, spec.get("accept") or []):
                allowed_mimes = ", ".join(spec.get("accept") or [])
                raise CapabilityError(
                    f"文件字段 {field} 不支持类型 {ctype}（允许：{allowed_mimes}）", 422, "invalid_request"
                )
            limit = min(global_max, spec["max_size_bytes"]) if spec.get("max_size_bytes") else global_max
            metadata = await _stream_upload_to_input(
                chunks_iter=_upload_file_chunks(upload),
                max_bytes=limit,
                service_id=service_id,
                mcp_key_id=mcp_key_id,
                call_id=call_id,
                filename=files.sanitize_filename(upload.filename),
                content_type=ctype,
                expires_at=expires_at,
            )
            prebound.append({"field": field, "file_id": metadata["file_id"]})
        return payload, prebound, call_id
    except Exception:
        if prebound:
            await asyncio.to_thread(external_mcp.cleanup_inline_inputs, call_id)
        raise
    finally:
        for _, upload in uploads:
            await upload.close()


@router.post("/v1/capabilities/{capability_id}/{operation}")
async def dispatch_capability(
    capability_id: str,
    operation: str,
    request: Request,
    db: Session = Depends(get_db),
    mcp_key=Depends(_mcp_key_dep),
):
    """通用能力调用入口。新应用只需实现 Provider.dispatch，无需再加专用 REST 路由。"""
    ensure_defaults()
    payload: dict[str, Any] = {}
    prebound_inputs: list[dict[str, Any]] | None = None
    pre_call_id: str | None = None
    if capability_id.startswith(external_mcp.PREFIX) or capability_id in MEDIA_CAPABILITIES or capability_id == "pexafy":
        if capability_id not in allowed_capability_ids(mcp_key):
            return _error(403, "permission_error", "MCP Key 未授权该能力")
        ctype = request.headers.get("content-type", "").lower()
        if capability_id.startswith(external_mcp.PREFIX) and ctype.startswith("multipart/form-data"):
            mcp_key_id = mcp_key.id
            db.commit()
            try:
                payload, prebound_inputs, pre_call_id = await _parse_external_multipart(
                    request,
                    capability_id=capability_id,
                    operation=operation,
                    mcp_key_id=mcp_key_id,
                )
            except CapabilityError as error:
                return _error(error.status_code, error.error_type, error.message, error.diagnostics)
        else:
            limit = (64 * 1024 if capability_id == "deepseek_tts" else MAX_JSON_BYTES) if capability_id in MEDIA_CAPABILITIES else external_mcp.MAX_PAYLOAD
            if capability_id == "pexafy":
                limit = PEXAFY_MAX_JSON
            elif capability_id.startswith(external_mcp.PREFIX):
                try:
                    _, _, tool = await asyncio.to_thread(external_mcp.lookup_tool, capability_id, operation)
                    if tool.get("input_files"):
                        limit = external_mcp.max_json_body_bytes()
                except CapabilityError:
                    pass
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > limit:
                    return _error(413, "payload_too_large", "调用参数过大")
                raw.extend(chunk)
            try:
                body = json.loads(raw) if raw else {}
                if not isinstance(body, dict):
                    raise ValueError
                payload = body
            except (ValueError, RecursionError):
                return _error(422, "invalid_request", "调用参数必须是 JSON 对象")
    elif request.headers.get("content-type", "").startswith("application/json"):
        try:
            body = await request.json()
            if isinstance(body, dict):
                payload = body
        except Exception:
            payload = {}
    try:
        result = await invoke_capability(
            db,
            mcp_key=mcp_key,
            capability_id=capability_id,
            operation=operation,
            payload=payload,
            prebound_inputs=prebound_inputs,
            call_id=pre_call_id,
        )
        if isinstance(result, ArtifactResult):
            return JSONResponse(result.envelope(), headers={"Cache-Control": "no-store"})
        return result
    except CapabilityError as error:
        return _error(error.status_code, error.error_type, error.message, error.diagnostics)


@router.get("/v1/capabilities/knowledge/bases")
async def knowledge_bases_compat(db: Session = Depends(get_db), mcp_key=Depends(_mcp_key_dep)):
    """兼容旧路径 → knowledge/list。"""
    ensure_defaults()
    try:
        return await invoke_capability(db, mcp_key=mcp_key, capability_id="knowledge", operation="list", payload={})
    except CapabilityError as error:
        return _error(error.status_code, error.error_type, error.message)


@router.post("/v1/capabilities/knowledge/search", response_model=KnowledgeSearchResponse)
async def knowledge_search_compat(
    payload: KnowledgeSearchRequest,
    db: Session = Depends(get_db),
    mcp_key=Depends(_mcp_key_dep),
):
    """兼容旧路径 → knowledge/search。"""
    ensure_defaults()
    try:
        result = await invoke_capability(
            db,
            mcp_key=mcp_key,
            capability_id="knowledge",
            operation="search",
            payload=payload.model_dump(),
        )
        return KnowledgeSearchResponse(**result)
    except CapabilityError as error:
        return _error(error.status_code, error.error_type, error.message)


@router.post("/v1/capabilities/docparse/jobs", status_code=201)
async def docparse_create_job(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    mcp_key=Depends(_mcp_key_dep),
):
    ensure_defaults()
    rec = begin_mcp_call(db, mcp_key, "docparse", "convert")
    if "docparse" not in allowed_capability_ids(mcp_key):
        rec.failure("MCP Key 未授权能力 docparse")
        return _error(403, "permission_error", "MCP Key 未授权能力 docparse")
    raw = await file.read()
    await file.close()
    job = None
    try:
        job = create_job(
            db,
            filename=file.filename or "upload.bin",
            raw=raw,
            created_by="key",
            mcp_key_id=mcp_key.id,
        )
        run_job(db, job, raw)
    except DocParseError as error:
        rec.failure(error.message)
        if job is not None:
            db.commit()
        return _error(error.status_code, error.error_type, error.message)
    rec.success()
    db.commit()
    return job_payload(job)


@router.get("/v1/capabilities/docparse/jobs/{job_id}")
def docparse_get_job(job_id: str, db: Session = Depends(get_db), mcp_key=Depends(_mcp_key_dep)):
    ensure_defaults()
    rec = begin_mcp_call(db, mcp_key, "docparse", "job")
    if "docparse" not in allowed_capability_ids(mcp_key):
        rec.failure("MCP Key 未授权能力 docparse")
        return _error(403, "permission_error", "MCP Key 未授权能力 docparse")
    try:
        job = get_owned_job(db, job_id, mcp_key.id)
    except DocParseError as error:
        rec.failure(error.message)
        return _error(error.status_code, error.error_type, error.message)
    rec.success()
    return job_payload(job)


@router.get("/v1/capabilities/docparse/jobs/{job_id}/result")
def docparse_result(job_id: str, db: Session = Depends(get_db), mcp_key=Depends(_mcp_key_dep)):
    ensure_defaults()
    rec = begin_mcp_call(db, mcp_key, "docparse", "result")
    if "docparse" not in allowed_capability_ids(mcp_key):
        rec.failure("MCP Key 未授权能力 docparse")
        return _error(403, "permission_error", "MCP Key 未授权能力 docparse")
    try:
        job = get_owned_job(db, job_id, mcp_key.id)
    except DocParseError as error:
        rec.failure(error.message)
        return _error(error.status_code, error.error_type, error.message)
    if job.status != "succeeded":
        rec.failure("任务尚未成功")
        return _error(400, "invalid_request", "任务尚未成功")
    rec.success()
    return job_payload(job, include_markdown=True)


@router.get("/v1/capabilities/docparse/jobs/{job_id}/download")
def docparse_download(job_id: str, db: Session = Depends(get_db), mcp_key=Depends(_mcp_key_dep)):
    ensure_defaults()
    rec = begin_mcp_call(db, mcp_key, "docparse", "result")
    if "docparse" not in allowed_capability_ids(mcp_key):
        rec.failure("MCP Key 未授权能力 docparse")
        return _error(403, "permission_error", "MCP Key 未授权能力 docparse")
    try:
        job = get_owned_job(db, job_id, mcp_key.id)
    except DocParseError as error:
        rec.failure(error.message)
        return _error(error.status_code, error.error_type, error.message)
    path = markdown_path(job.id)
    if job.status != "succeeded" or not path.is_file():
        rec.failure("结果不存在")
        return _error(404, "not_found", "结果不存在")
    rec.success()
    filename = job.source_name.rsplit(".", 1)[0] + ".md"
    return FileResponse(path, media_type="text/markdown; charset=utf-8", filename=filename)


@router.get("/v1/capabilities/{capability_id}", response_model=McpCapabilityOut)
def get_capability(capability_id: str, mcp_key=Depends(_mcp_key_dep), db: Session = Depends(get_db)):
    ensure_defaults()
    if capability_id.startswith(external_mcp.PREFIX):
        if capability_id not in allowed_capability_ids(mcp_key):
            return _error(403, "permission_error", "MCP Key 未授权该能力")
        rows = external_mcp.catalog(db, allowed={capability_id})
        return McpCapabilityOut(**rows[0]) if rows else _error(404, "not_found", "外部能力不可用")
    provider = get_provider(capability_id)
    if provider is None or provider.spec.status != "enabled":
        raise HTTPException(
            status_code=404,
            detail={"error": {"type": "not_found", "message": "能力不存在或已停用"}},
        )
    if capability_id not in allowed_capability_ids(mcp_key):
        raise HTTPException(
            status_code=403,
            detail={"error": {"type": "permission_error", "message": f"MCP Key 未授权能力 {capability_id}"}},
        )
    return _spec_out(provider.spec)
