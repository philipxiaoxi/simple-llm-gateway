from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

import jwt
from fastapi import HTTPException
from jsonschema import Draft202012Validator, SchemaError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import Integer, delete, func, select, text, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.capabilities.base import CapabilityError
from app.clock import utcnow
from app.config import DEFAULT_RESOURCE_TOKEN_TTL_SECONDS, get_settings
from app.db import get_session_factory
from app.models import (
    ExternalMcpArtifact,
    ExternalMcpCall,
    ExternalMcpCredential,
    ExternalMcpHeartbeat,
    ExternalMcpInputFile,
    ExternalMcpInstance,
    ExternalMcpService,
)
from app.services import external_mcp_artifacts as files

PREFIX = "ext_"
HEARTBEAT_SECONDS = 15
LEASE_SECONDS = 45
MAX_PAYLOAD = 128 * 1024
QUEUE_LIMIT = 64
INSTANCE_LIMIT = 16
PER_INSTANCE_LIMIT = 8
AUDIENCE = "external-mcp-instance"
# Reserve a sentinel in the existing NOT NULL column; the public API models it as null.
NEVER_EXPIRES = datetime.max
Operation = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
MimeAccept = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=files.MIME_ACCEPT_PATTERN)]


class InputFileSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: Operation
    description: str = Field(default="", max_length=500)
    required: bool = False
    multiple: bool = False
    accept: list[MimeAccept] = Field(default_factory=list, max_length=16)
    max_size_bytes: int | None = Field(default=None, strict=True, gt=0)


class Tool(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Operation
    description: str = Field(min_length=1, max_length=1000)
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    example: dict[str, Any] | None = None
    returns: str = Field(default="", max_length=1000)
    timeout_seconds: int = Field(default=20, ge=1, le=300)
    side_effects: bool = True
    input_files: list[InputFileSpec] = Field(default_factory=list, max_length=files.MAX_INPUT_FILES)


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    protocol_version: Literal["external-mcp/v1"]
    instance_id: UUID
    version: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=2000)
    notes: list[Annotated[str, StringConstraints(max_length=500)]] = Field(default_factory=list, max_length=8)
    tools: list[Tool] = Field(min_length=1, max_length=32)


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dispatch_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    ok: bool
    result: dict[str, Any] | None = None
    error: dict[str, str] | None = None
    artifact_ids: list[files.ArtifactId] = Field(default_factory=list, max_length=files.MAX_FILES)


def fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"error": {"type": code, "message": message}})


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def bounded_json(value: Any) -> str:
    try:
        raw = encode(value)
        if len(raw.encode()) <= MAX_PAYLOAD:
            return raw
    except (ValueError, RecursionError, UnicodeError):
        raise fail(422, "invalid_json", "JSON 内容无效") from None
    raise fail(413, "payload_too_large", "JSON 内容过大")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def stamp(value) -> str:
    return value.replace(tzinfo=UTC).isoformat()


def record_heartbeat(db: Session, service: ExternalMcpService, now: datetime) -> None:
    if service.heartbeat_since is None:
        service.heartbeat_since = now
    # Store one row per service per minute, not one row per instance or heartbeat.
    bucket = int(now.replace(tzinfo=UTC).timestamp()) // 60 * 60
    statement = insert(ExternalMcpHeartbeat).values(service_id=service.id, bucket=bucket, count=1)
    db.execute(statement.on_conflict_do_update(
        index_elements=[ExternalMcpHeartbeat.service_id, ExternalMcpHeartbeat.bucket],
        set_={"count": ExternalMcpHeartbeat.count + 1},
    ))


def heartbeat_history(db: Session, service: ExternalMcpService, period: str, now: datetime) -> dict:
    step, size = (60, 60) if period == "1h" else (900, 96)
    end = int(now.replace(tzinfo=UTC).timestamp()) // step * step + step
    start = end - size * step
    grouped = (ExternalMcpHeartbeat.bucket / step).cast(Integer) * step
    counts = dict(db.execute(select(grouped, func.sum(ExternalMcpHeartbeat.count)).where(
        ExternalMcpHeartbeat.service_id == service.id, ExternalMcpHeartbeat.bucket >= start,
        ExternalMcpHeartbeat.bucket < end,
    ).group_by(grouped)).all())
    since = service.heartbeat_since.replace(tzinfo=UTC).timestamp() if service.heartbeat_since else None
    return {"period": period, "start": start, "bucket_seconds": step,
            "observed_until": int(now.replace(tzinfo=UTC).timestamp()),
            "counts": [counts.get(bucket, 0) if since is not None and bucket + step > since else None
                       for bucket in range(start, end, step)]}


@contextmanager
def write_session():
    with get_session_factory()() as db, db.begin():
        # SQLite serializes read-modify-write so remove, renew and claim cannot race.
        if db.bind is not None and db.bind.dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        yield db


def validate_manifest(registration: Registration) -> str:
    manifest = registration.model_dump(mode="json", exclude={"instance_id"})
    # Omit empty input_files so existing services without binary inputs produce byte-identical manifests.
    for tool_dict in manifest["tools"]:
        if not tool_dict.get("input_files"):
            tool_dict.pop("input_files", None)
    encoded = bounded_json(manifest)

    def check(value: Any, depth: int = 0):
        if depth > 14:
            raise fail(422, "invalid_schema", "工具 schema 嵌套过深")
        if isinstance(value, dict):
            if {"$ref", "$dynamicRef", "$recursiveRef", "pattern", "patternProperties"} & value.keys():
                raise fail(422, "invalid_schema", "首版 schema 不支持引用和正则表达式")
            for nested in value.values():
                check(nested, depth + 1)
        elif isinstance(value, list):
            for nested in value:
                check(nested, depth + 1)

    names: set[str] = set()
    max_input = files.max_input_bytes()
    for tool in registration.tools:
        if tool.name in names or tool.name == "models":
            raise fail(422, "invalid_tool_name", "工具重名或使用了保留名称")
        names.add(tool.name)
        for schema in (tool.input_schema, tool.output_schema):
            if schema is None:
                continue
            if schema.get("type") != "object":
                raise fail(422, "invalid_schema", "工具 schema 必须声明 object 类型")
            check(schema)
            try:
                Draft202012Validator.check_schema(schema)
            except SchemaError:
                raise fail(422, "invalid_schema", "工具 JSON Schema 无效") from None
        if tool.example is not None and not Draft202012Validator(tool.input_schema).is_valid(tool.example):
            raise fail(422, "invalid_example", "工具示例不符合输入 schema")
        if tool.input_files:
            props = tool.input_schema.get("properties")
            if isinstance(props, dict) and "input_files" in props:
                raise fail(422, "invalid_schema", "声明 input_files 时，input_schema 不能同时定义 input_files 字段")
            fields: set[str] = set()
            for spec in tool.input_files:
                if spec.field in fields or spec.field in {"arguments", "input_files"}:
                    raise fail(422, "invalid_input_files", "input_files 字段名重复或使用了保留名称")
                if spec.max_size_bytes is not None and spec.max_size_bytes > max_input:
                    raise fail(422, "invalid_input_files", f"文件字段 {spec.field} 的大小上限超过网关允许的最大值")
                fields.add(spec.field)
    return encoded


def augment_tool_input_schema(tool: dict, capability_id: str) -> dict:
    specs = tool.get("input_files") or []
    if not specs:
        return tool["input_schema"]
    base = tool["input_schema"]
    schema = dict(base)
    props = dict(base.get("properties") or {})
    file_props: dict[str, Any] = {}
    file_required: list[str] = []
    for spec in specs:
        hints = []
        if spec.get("description"):
            hints.append(spec["description"])
        if spec.get("accept"):
            hints.append(f"允许类型：{', '.join(spec['accept'])}")
        if spec.get("max_size_bytes"):
            mb = max(1, round(spec["max_size_bytes"] / (1024 * 1024), 1))
            hints.append(f"单文件上限约 {mb} MiB")
        hints.append(
            f"传预上传 file_id（POST /v1/capabilities/{capability_id}/input-files）"
            "或小文件对象 {filename, content_type, content_base64}；"
            f"REST 亦可直接 multipart/form-data 字段 {spec['field']} 上传"
        )
        desc = "；".join(hints)
        if spec.get("multiple"):
            file_props[spec["field"]] = {"type": "array", "items": {"type": "string"}, "description": desc}
        else:
            file_props[spec["field"]] = {"type": "string", "description": desc}
        if spec.get("required"):
            file_required.append(spec["field"])
    file_schema: dict[str, Any] = {
        "type": "object",
        "description": f"二进制输入文件引用（先通过 POST /v1/capabilities/{capability_id}/input-files 上传获得 file_id）",
        "properties": file_props,
        "additionalProperties": False,
    }
    if file_required:
        file_schema["required"] = file_required
    props["input_files"] = file_schema
    schema["properties"] = props
    if file_required:
        required = list(base.get("required") or [])
        if "input_files" not in required:
            required.append("input_files")
        schema["required"] = required
    return schema


def live_instances(now):
    return (
        select(ExternalMcpInstance)
        .join(ExternalMcpCredential, ExternalMcpCredential.id == ExternalMcpInstance.credential_id)
        .join(ExternalMcpService, ExternalMcpService.id == ExternalMcpInstance.service_id)
        .where(
            ExternalMcpCredential.service_id == ExternalMcpInstance.service_id,
            ExternalMcpService.deleted_at.is_(None),
            ExternalMcpInstance.expires_at > now,
            ExternalMcpCredential.expires_at > now,
            ExternalMcpCredential.revoked_at.is_(None),
        )
    )


def catalog(db: Session, *, include_offline: bool = False, allowed: set[str] | None = None) -> list[dict]:
    query = select(ExternalMcpService).where(ExternalMcpService.manifest != "", ExternalMcpService.deleted_at.is_(None)).order_by(ExternalMcpService.name)
    if allowed is not None:
        ids = [cid[len(PREFIX):] for cid in allowed if cid.startswith(PREFIX)]
        if not ids:
            return []
        query = query.where(ExternalMcpService.id.in_(ids))
    instances = db.scalars(live_instances(utcnow())).all()
    online = {(instance.service_id, instance.revision) for instance in instances}
    rows = []
    for service in db.scalars(query):
        is_online = (service.id, digest(service.manifest)) in online
        if not is_online and not include_offline:
            continue
        manifest = json.loads(service.manifest)
        cid = PREFIX + service.id
        tools = []
        rest_endpoints = []
        has_binary_inputs = False
        for tool in manifest["tools"]:
            has_files = bool(tool.get("input_files"))
            if has_files:
                has_binary_inputs = True
            tool_entry = dict(
                tool,
                name=f"{cid}_{tool['name']}",
                operation=tool["name"],
                input_schema=augment_tool_input_schema(tool, cid),
            )
            tools.append(tool_entry)
            rest_endpoints.append({
                "method": "POST",
                "path": f"/v1/capabilities/{cid}/{tool['name']}",
                "summary": tool["description"],
                "content_type": "multipart/form-data | application/json" if has_files else "application/json",
                "example_body": tool["example"],
            })
        notes = list(manifest["notes"])
        if has_binary_inputs:
            rest_endpoints.insert(0, {
                "method": "POST",
                "path": f"/v1/capabilities/{cid}/input-files",
                "summary": "预上传二进制输入文件（视频/音频/文档等），返回 file_id 供 REST JSON 或 MCP 调用引用",
                "content_type": "multipart/form-data",
            })
            notes.append(
                f"支持二进制文件输入：REST 可直接对工具接口发送 multipart/form-data，或先调用 POST /v1/capabilities/{cid}/input-files "
                f"预上传获取 file_id 后在 JSON / MCP 的 input_files 中引用；单文件上限 {files.max_input_bytes() // (1024 * 1024)} MiB，"
                f"小文件亦可在 input_files 中内联 content_base64（解码上限 {files.max_inline_input_bytes() // (1024 * 1024)} MiB）。"
            )
        rows.append({
            "capability_id": cid, "name": service.name, "description": manifest["description"],
            "category": "external", "version": manifest["version"], "status": "enabled" if is_online else "offline",
            "source": "external", "admin_path": "", "icon": "", "permissions": [], "input_schema": {}, "tools": tools,
            "integration": {"notes": notes, "rest_endpoints": rest_endpoints},
        })
    return rows


def lookup_tool(capability_id: str, operation: str, *, require_online: bool = False) -> tuple[str, str, dict]:
    service_id = capability_id[len(PREFIX):]
    with get_session_factory()() as db:
        service = db.get(ExternalMcpService, service_id)
        if service is None or service.deleted_at or not service.manifest:
            raise CapabilityError("外部能力不存在", 404, "not_found")
        revision = digest(service.manifest)
        tool = next((item for item in json.loads(service.manifest)["tools"] if item["name"] == operation), None)
        if tool is None:
            raise CapabilityError("外部工具不存在", 404, "not_found")
        if require_online and not has_worker(db, service_id, revision, utcnow()):
            raise CapabilityError("外部服务离线", 503, "service_offline")
        return service_id, revision, tool


def service_accepts_input_files(capability_id: str) -> str:
    service_id = capability_id[len(PREFIX):]
    with get_session_factory()() as db:
        service = db.get(ExternalMcpService, service_id)
        if service is None or service.deleted_at or not service.manifest:
            raise CapabilityError("外部能力不存在", 404, "not_found")
        tools = json.loads(service.manifest).get("tools") or []
        if not any(tool.get("input_files") for tool in tools):
            raise CapabilityError("该外部服务未声明文件输入", 422, "invalid_request")
        return service_id


def max_json_body_bytes() -> int:
    # Base64 expands binary by ~4/3; bound raw JSON requests for tools declaring input_files.
    return max(MAX_PAYLOAD, int(files.max_inline_input_bytes() * 4 / 3) + 2 * MAX_PAYLOAD)


def expire_call_inline_inputs(db: Session, call_ids: list[str], now: datetime) -> None:
    if not call_ids:
        return
    rows = db.scalars(select(ExternalMcpInputFile).where(ExternalMcpInputFile.call_id.in_(call_ids))).all()
    for row in rows:
        files.input_file_path(row.id).unlink(missing_ok=True)
        files.input_file_path(row.id, partial=True).unlink(missing_ok=True)
        db.delete(row)


def cleanup_inline_inputs(call_id: str) -> None:
    with write_session() as db:
        expire_call_inline_inputs(db, [call_id], utcnow())


def split_tool(name: str) -> tuple[str, str] | None:
    if not name.startswith(PREFIX):
        return None
    service, separator, operation = name[len(PREFIX):].partition("_")
    return (PREFIX + service, operation) if separator and len(service) == 16 and operation else None


def lease_token(instance: ExternalMcpInstance) -> str:
    return jwt.encode({
        "aud": AUDIENCE, "sub": instance.instance_id, "sid": instance.service_id, "epoch": instance.epoch,
        "exp": utcnow().replace(tzinfo=UTC) + timedelta(seconds=DEFAULT_RESOURCE_TOKEN_TTL_SECONDS),
    }, get_settings().app_secret_key, algorithm="HS256")


def lease_claims(token: str, instance_id: str) -> dict:
    try:
        claims = jwt.decode(token, get_settings().app_secret_key, algorithms=["HS256"], audience=AUDIENCE,
                            options={"require": ["sub", "sid", "epoch", "exp"]})
        if claims["sub"] == instance_id and isinstance(claims["sid"], str) and isinstance(claims["epoch"], str):
            return claims
    except jwt.PyJWTError:
        pass
    raise fail(401, "invalid_lease_token", "实例令牌无效或已过期")


def require_lease(db: Session, claims: dict, now) -> ExternalMcpInstance:
    instance = db.get(ExternalMcpInstance, (claims["sid"], claims["sub"]))
    if instance is None or instance.epoch != claims["epoch"]:
        raise fail(410, "registration_missing", "实例注册不存在，请重新注册")
    if instance.expires_at <= now:
        raise fail(410, "lease_expired", "租约已到期，请重新注册")
    credential = db.get(ExternalMcpCredential, instance.credential_id)
    if credential is None or credential.revoked_at or credential.expires_at <= now:
        raise fail(401, "inactive_credential", "注册凭证已过期或撤销")
    service = db.get(ExternalMcpService, instance.service_id)
    if service is None or service.deleted_at or instance.revision != digest(service.manifest):
        raise fail(410, "registration_missing", "实例清单已更新，请重新注册")
    return instance


def has_worker(db: Session, service_id: str, revision: str, now) -> bool:
    return db.scalar(live_instances(now).where(
        ExternalMcpInstance.service_id == service_id, ExternalMcpInstance.revision == revision,
    ).limit(1)) is not None


def _bind_input_files(
    db: Session,
    *,
    service_id: str,
    tool: dict,
    call_id: str,
    deadline: datetime,
    now: datetime,
    mcp_key_id: int | None,
    raw_input_files: Any,
    prebound_inputs: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    specs_list = tool.get("input_files") or []
    if not specs_list:
        if prebound_inputs:
            raise CapabilityError("该工具不支持上传文件", 422, "invalid_request")
        return [], []
    specs = {spec["field"]: spec for spec in specs_list}
    grouped: dict[str, list[dict[str, Any]]] = {field: [] for field in specs}
    created_ids: list[str] = []
    used_storage = files.total_storage_used(db)
    quota = files.storage_quota_bytes()
    global_max = files.max_input_bytes()
    inline_max = files.max_inline_input_bytes()

    def _check_spec(field: str, content_type: str, size_bytes: int) -> None:
        spec = specs[field]
        limit = min(global_max, spec["max_size_bytes"]) if spec.get("max_size_bytes") else global_max
        if size_bytes <= 0:
            raise CapabilityError(f"文件字段 {field} 内容不能为空", 422, "invalid_request")
        if size_bytes > limit:
            raise CapabilityError(f"文件字段 {field} 超过大小上限", 413, "payload_too_large")
        if not files.mime_matches(content_type, spec.get("accept") or []):
            raise CapabilityError(f"文件字段 {field} 不支持类型 {content_type}", 422, "invalid_request")

    def _entry(field: str, row: ExternalMcpInputFile) -> dict[str, Any]:
        return {
            "field": field,
            "file_id": row.id,
            "filename": row.filename,
            "content_type": row.content_type,
            "size_bytes": row.size_bytes,
            "expires_at": stamp(row.expires_at),
        }

    for item in prebound_inputs or []:
        field = item.get("field")
        file_id = item.get("file_id")
        if field not in specs or not isinstance(file_id, str):
            raise CapabilityError("上传的文件字段未在工具清单中声明", 422, "invalid_request")
        row = db.get(ExternalMcpInputFile, file_id)
        if row is None or row.service_id != service_id or row.call_id != call_id or not files.input_file_path(row.id).is_file():
            raise CapabilityError("上传的临时文件不可用", 422, "invalid_request")
        _check_spec(field, row.content_type, row.size_bytes)
        min_expiry = deadline + timedelta(seconds=30)
        if row.expires_at < min_expiry:
            row.expires_at = min_expiry
        grouped[field].append(_entry(field, row))

    if raw_input_files is not None:
        if not isinstance(raw_input_files, dict):
            raise CapabilityError("input_files 必须是对象", 422, "invalid_request")
        for field, value in raw_input_files.items():
            if field not in specs:
                raise CapabilityError(f"未知文件字段: {field}", 422, "invalid_request")
            spec = specs[field]
            if isinstance(value, list):
                if not spec.get("multiple"):
                    raise CapabilityError(f"文件字段 {field} 不支持多文件数组", 422, "invalid_request")
                items = value
            else:
                items = [value]
            for entry in items:
                if isinstance(entry, str):
                    if not re.fullmatch(files.ID_PATTERN, entry):
                        raise CapabilityError(f"文件字段 {field} 的 file_id 无效", 422, "invalid_request")
                    row = db.get(ExternalMcpInputFile, entry)
                    if (
                        row is None
                        or row.service_id != service_id
                        or row.call_id is not None
                        or row.expires_at <= now
                        or (mcp_key_id is not None and row.mcp_key_id != mcp_key_id)
                        or not files.input_file_path(row.id).is_file()
                    ):
                        raise CapabilityError(f"文件 {entry} 不存在、无权访问或已过期", 404, "not_found")
                    _check_spec(field, row.content_type, row.size_bytes)
                    min_expiry = deadline + timedelta(seconds=30)
                    if row.expires_at < min_expiry:
                        row.expires_at = min_expiry
                    grouped[field].append(_entry(field, row))
                elif isinstance(entry, dict):
                    encoded_b64 = entry.get("content_base64")
                    if not isinstance(encoded_b64, str) or not encoded_b64:
                        raise CapabilityError(f"文件字段 {field} 缺少有效的 content_base64", 422, "invalid_request")
                    if len(encoded_b64) > int(inline_max * 4 / 3) + 16:
                        raise CapabilityError(f"文件字段 {field} 内联文件超过大小上限，请改用 multipart 或预上传接口", 413, "payload_too_large")
                    try:
                        raw_bytes = base64.b64decode(encoded_b64, validate=True)
                    except (ValueError, binascii.Error):
                        raise CapabilityError(f"文件字段 {field} 的 content_base64 无效", 422, "invalid_request") from None
                    if len(raw_bytes) > inline_max:
                        raise CapabilityError(f"文件字段 {field} 内联文件超过大小上限，请改用 multipart 或预上传接口", 413, "payload_too_large")
                    filename = files.sanitize_filename(entry.get("filename") if isinstance(entry.get("filename"), str) else None)
                    ctype = files.normalize_content_type(entry.get("content_type") if isinstance(entry.get("content_type"), str) else None)
                    _check_spec(field, ctype, len(raw_bytes))
                    if used_storage + len(raw_bytes) > quota:
                        raise CapabilityError("临时文件存储已达上限", 429, "artifact_storage_limit")
                    file_id = secrets.token_hex(16)
                    dest = files.input_file_path(file_id)
                    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    dest.write_bytes(raw_bytes)
                    created_ids.append(file_id)
                    used_storage += len(raw_bytes)
                    row = ExternalMcpInputFile(
                        id=file_id,
                        service_id=service_id,
                        mcp_key_id=mcp_key_id or 0,
                        call_id=call_id,
                        filename=filename,
                        content_type=ctype,
                        size_bytes=len(raw_bytes),
                        expires_at=deadline + timedelta(seconds=30),
                    )
                    db.add(row)
                    grouped[field].append(_entry(field, row))
                else:
                    raise CapabilityError(f"文件字段 {field} 格式无效，请传 file_id 或内联文件对象", 422, "invalid_request")

    bound: list[dict[str, Any]] = []
    for spec in specs_list:
        field = spec["field"]
        items = grouped[field]
        if spec.get("required") and not items:
            raise CapabilityError(f"缺少必填输入文件: {field}", 422, "invalid_request")
        if not spec.get("multiple") and len(items) > 1:
            raise CapabilityError(f"文件字段 {field} 仅支持单个文件", 422, "invalid_request")
        bound.extend(items)
    if len(bound) > files.MAX_INPUT_FILES:
        raise CapabilityError(f"单次调用最多携带 {files.MAX_INPUT_FILES} 个输入文件", 422, "invalid_request")
    return bound, created_ids


def enqueue(
    capability_id: str,
    operation: str,
    arguments: dict,
    call_id: str,
    *,
    mcp_key_id: int | None = None,
    prebound_inputs: list[dict[str, Any]] | None = None,
):
    service_id = capability_id[len(PREFIX):]
    created_ids: list[str] = []
    try:
        with write_session() as db:
            service = db.get(ExternalMcpService, service_id)
            if service is None or service.deleted_at or not service.manifest:
                raise CapabilityError("外部能力不存在", 404, "not_found")
            revision = digest(service.manifest)
            tool = next((tool for tool in json.loads(service.manifest)["tools"] if tool["name"] == operation), None)
            if tool is None:
                raise CapabilityError("外部工具不存在", 404, "not_found")
            args = dict(arguments)
            raw_input_files = args.pop("input_files", None) if tool.get("input_files") else None
            try:
                body = bounded_json(args)
            except HTTPException as exc:
                raise CapabilityError("调用参数无效或过大", exc.status_code, "invalid_request") from exc
            if not Draft202012Validator(tool["input_schema"]).is_valid(args):
                raise CapabilityError("参数不符合工具输入 schema", 422, "invalid_request")
            now = utcnow()
            if not has_worker(db, service_id, revision, now):
                raise CapabilityError("外部服务离线", 503, "service_offline")
            count = db.scalar(select(func.count()).select_from(ExternalMcpCall).where(
                ExternalMcpCall.service_id == service_id, ExternalMcpCall.deadline > now,
                ExternalMcpCall.state.in_(("queued", "claimed")),
            ))
            if count is not None and count >= QUEUE_LIMIT:
                raise CapabilityError("外部服务繁忙", 429, "rate_limit_error")
            deadline = now + timedelta(seconds=tool["timeout_seconds"])
            bound_inputs, created_ids = _bind_input_files(
                db,
                service_id=service_id,
                tool=tool,
                call_id=call_id,
                deadline=deadline,
                now=now,
                mcp_key_id=mcp_key_id,
                raw_input_files=raw_input_files,
                prebound_inputs=prebound_inputs,
            )
            db.add(ExternalMcpCall(
                id=call_id, service_id=service_id, revision=revision,
                operation=operation, arguments=body, inputs=encode(bound_inputs), deadline=deadline,
            ))
        return service_id, revision, deadline
    except Exception:
        for file_id in created_ids:
            files.input_file_path(file_id).unlink(missing_ok=True)
        if prebound_inputs:
            cleanup_inline_inputs(call_id)
        raise


def poll_result(call_id: str, service_id: str, revision: str, deadline) -> dict | None:
    with get_session_factory()() as db:
        call = db.get(ExternalMcpCall, call_id)
        if call is not None and call.state == "done" and call.result is not None:
            result = json.loads(call.result)
            if not result["ok"]:
                error = result["error"]
                http_status = {"invalid_request": 422, "not_found": 404, "timeout": 504}.get(error["type"], 502)
                raise CapabilityError(error["message"], http_status, error["type"])
            ids = result.get("artifact_ids", [])
            if not ids:
                return result["result"]
            base = files.public_base()
            artifacts = []
            for identifier in ids:
                artifact = db.get(ExternalMcpArtifact, identifier)
                if (artifact is None or artifact.call_id != call.id or artifact.dispatch_id != call.dispatch_id
                        or artifact.state != "published" or artifact.expires_at <= utcnow()):
                    raise CapabilityError("外部工具文件不可用", 502, "external_error")
                artifacts.append(files.delivery_metadata(artifact, base))
            return files.ArtifactResult(result["result"], artifacts)
        now = utcnow()
        if now >= deadline:
            raise CapabilityError("外部工具调用超时", 504, "timeout")
        if call is None or call.state == "cancelled" or not has_worker(db, service_id, revision, now):
            raise CapabilityError("外部服务已离线", 503, "service_offline")
        if call.epoch and db.scalar(live_instances(now).where(
            ExternalMcpInstance.service_id == service_id, ExternalMcpInstance.epoch == call.epoch,
        )) is None:
            raise CapabilityError("接单实例已离线", 503, "service_offline")
        return None


def cancel(call_id: str) -> None:
    # Do not requeue claimed work: external side effects may have already occurred.
    with write_session() as db:
        now = utcnow()
        db.execute(update(ExternalMcpCall).where(ExternalMcpCall.id == call_id,
            ExternalMcpCall.state.in_(("queued", "claimed"))).values(state="cancelled", arguments="{}", inputs="[]"))
        expire_call_inline_inputs(db, [call_id], now)


async def invoke(
    capability_id: str,
    operation: str,
    arguments: dict,
    *,
    mcp_key_id: int | None = None,
    prebound_inputs: list[dict[str, Any]] | None = None,
    call_id: str | None = None,
) -> dict:
    call_id = call_id or secrets.token_hex(16)
    submitted = asyncio.create_task(asyncio.to_thread(
        enqueue,
        capability_id,
        operation,
        arguments,
        call_id,
        mcp_key_id=mcp_key_id,
        prebound_inputs=prebound_inputs,
    ))
    try:
        service_id, revision, deadline = await asyncio.shield(submitted)
    except asyncio.CancelledError:
        try:
            await submitted
        except Exception:
            pass
        else:
            await asyncio.to_thread(cancel, call_id)
        raise
    delivered = False
    try:
        while True:
            result = await asyncio.to_thread(poll_result, call_id, service_id, revision, deadline)
            if result is not None:
                delivered = True
                return result
            await asyncio.sleep(0.2)
    finally:
        if not delivered:
            await asyncio.to_thread(cancel, call_id)


async def cleanup_loop() -> None:
    while True:
        await asyncio.sleep(60)
        await asyncio.to_thread(cleanup)


def cleanup() -> None:
    now = utcnow()
    cutoff = now - timedelta(minutes=5)
    with write_session() as db:
        files.cleanup_expired(db, now)
        db.execute(delete(ExternalMcpCall).where(ExternalMcpCall.deadline < cutoff))
        db.execute(delete(ExternalMcpInstance).where(ExternalMcpInstance.expires_at < cutoff))
        retention = int((utcnow() - timedelta(days=7)).replace(tzinfo=UTC).timestamp())
        db.execute(delete(ExternalMcpHeartbeat).where(ExternalMcpHeartbeat.bucket < retention))
