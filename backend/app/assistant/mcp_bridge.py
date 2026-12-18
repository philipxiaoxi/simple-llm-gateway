"""内置 AI 助手访问 MCP 广场（含内置能力与外部 SDK 服务）的桥接层。

助手不要求用户配置 MCP Key：按管理员权限与助手设置自动维护一把隐藏的 MCP Key（MCP Key
列表里不可见），并把它作为能力调用的主体。权限边界有两层：

1. 助手工具层按 `CAPABILITY_VIEW_PERMISSIONS` + 助手能力开关 + 外部服务 `allow_assistant` 过滤；
2. 隐藏 Key 的能力白名单每次按管理员当前权限与配置同步，即使绕过工具层也无法越权。

同时支持：
- 外部 SDK 服务的动态发现、在线/离线状态感知、`side_effects` 分级审批、动态超时与实时进度回调；
- `ArtifactResult` 产物展平与会话内可接力附件登记；
- 聊天附件 `attachment_id` 自动转绑为外部 SDK `input_files` 或 DeepSeek OCR/ASR / DocParse 输入；
- DeepSeek TTS 音频结果自动落盘为可播放的会话附件。
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.assistant.attachments import (
    ATTACHMENT_TTL,
    attachment_file_path,
    attachment_payload,
    bind_attachment_as_external_input,
    get_owned_attachment,
    read_attachment_bytes,
    register_external_artifact_ref,
)
from app.capabilities import (
    ensure_defaults,
    get_provider,
    invoke_tool,
    list_specs,
    list_tool_defs,
    resolve_tool,
)
from app.capabilities.base import CapabilityError, McpToolDef
from app.clock import utcnow
from app.db import get_session_factory
from app.models import (
    Admin,
    AssistantAttachment,
    AssistantIdentity,
    AssistantSettings,
    ExternalMcpService,
    McpKey,
)
from app.permissions import CAPABILITY_VIEW_PERMISSIONS
from app.services import external_mcp
from app.services.external_mcp_artifacts import ArtifactResult
from app.services.mcp_auth import create_mcp_key_record, replace_mcp_key_capabilities
from app.services.mcp_logs import record_mcp_call
from app.services.permission_guard import has_permission, permissions_for_admin

ASSISTANT_KEY_NAME = "内置 AI 助手"
DEFAULT_MCP_TIMEOUT_SECONDS = 120
MAX_EXTERNAL_TIMEOUT_SECONDS = 630
DEEPSEEK_MEDIA_CAPABILITIES = frozenset({"deepseek_asr", "deepseek_tts", "deepseek_ocr"})

# 明确只读的工具；未列出但以只读后缀结尾的也按只读处理
_READ_ONLY_EXACT = frozenset(
    {
        "diagram_get_source",
        "docparse_job",
        "docparse_result",
        "douyin_job",
        "douyin_result",
        "image_job",
        "image_result",
        "video_job",
        "video_result",
        "deepseek_search",
        "deepseek_fetch",
        "deepseek_ocr",
        "deepseek_asr",
    }
)
_READ_ONLY_SUFFIXES = (
    "_search",
    "_get",
    "_random",
    "_list",
    "_status",
    "_schema",
    "_models",
    "_result",
    "_config",
    "_access_info",
)
# 创建类写操作：直接执行，不需要审批（生成 / 解析 / 部署 / 上报 / 语音合成）
_DIRECT_WRITE = frozenset(
    {
        "diagram_create",
        "docparse_convert",
        "douyin_parse",
        "image_generate",
        "info_report",
        "info_report_batch",
        "site_deploy",
        "video_generate",
        "deepseek_tts",
    }
)


@dataclass(frozen=True)
class CapabilityPolicy:
    allow_external_mcp: bool = True
    external_mcp_allowlist: frozenset[str] = frozenset()
    allow_deepseek_web: bool = False
    allow_deepseek_media: bool = False


@dataclass
class ResolvedTool:
    capability_id: str
    capability_name: str
    tool: McpToolDef
    source: str = "builtin"  # "builtin" | "external"
    online: bool = True
    side_effects: bool | None = None
    timeout_seconds: int = DEFAULT_MCP_TIMEOUT_SECONDS
    input_files: list[dict[str, Any]] = field(default_factory=list)
    service_id: str = ""


def load_policy(db: Session | None = None) -> CapabilityPolicy:
    own = db is None
    session = db or get_session_factory()()
    try:
        row = session.scalar(select(AssistantSettings).order_by(AssistantSettings.id).limit(1))
        if row is None:
            return CapabilityPolicy()
        raw_allowlist = getattr(row, "external_mcp_allowlist_json", "[]") or "[]"
        try:
            parsed = json.loads(raw_allowlist)
            allowlist = frozenset(
                str(item).strip() for item in parsed if isinstance(item, str) and item.strip()
            ) if isinstance(parsed, list) else frozenset()
        except (TypeError, ValueError):
            allowlist = frozenset()
        return CapabilityPolicy(
            allow_external_mcp=bool(getattr(row, "allow_external_mcp", True)),
            external_mcp_allowlist=allowlist,
            allow_deepseek_web=bool(getattr(row, "allow_deepseek_web", False)),
            allow_deepseek_media=bool(getattr(row, "allow_deepseek_media", False)),
        )
    except Exception:  # noqa: BLE001
        return CapabilityPolicy()
    finally:
        if own:
            session.close()


def tool_access(
    tool_name: str, *, is_external: bool = False, side_effects: bool | None = None
) -> str:
    """read：只读；write：直接执行的创建类写操作；approval：需要用户确认的破坏性/副作用操作。"""

    if is_external or tool_name.startswith(external_mcp.PREFIX):
        if side_effects is False:
            return "read"
        return "approval"
    if tool_name in _READ_ONLY_EXACT or tool_name.endswith(_READ_ONLY_SUFFIXES):
        return "read"
    if tool_name in _DIRECT_WRITE:
        return "write"
    return "approval"


def _has_external_permission(permissions: set[str]) -> bool:
    return has_permission(permissions, "mcp_external:view") or has_permission(
        permissions, "mcp_external:manage"
    )


def capability_permits(
    permissions: set[str],
    capability_id: str,
    *,
    policy: CapabilityPolicy | None = None,
) -> bool:
    active_policy = policy if policy is not None else load_policy()
    if capability_id == "deepseek_web":
        if not active_policy.allow_deepseek_web:
            return False
        codes = CAPABILITY_VIEW_PERMISSIONS.get(capability_id, ())
        return bool(codes) and any(has_permission(permissions, code) for code in codes)
    if capability_id in DEEPSEEK_MEDIA_CAPABILITIES:
        if not active_policy.allow_deepseek_media:
            return False
        codes = CAPABILITY_VIEW_PERMISSIONS.get(capability_id, ())
        return bool(codes) and any(has_permission(permissions, code) for code in codes)
    if capability_id.startswith(external_mcp.PREFIX):
        if not active_policy.allow_external_mcp or not _has_external_permission(permissions):
            return False
        if active_policy.external_mcp_allowlist:
            service_id = capability_id[len(external_mcp.PREFIX) :]
            if (
                capability_id not in active_policy.external_mcp_allowlist
                and service_id not in active_policy.external_mcp_allowlist
            ):
                return False
        return True
    codes = CAPABILITY_VIEW_PERMISSIONS.get(capability_id, ())
    return bool(codes) and any(has_permission(permissions, code) for code in codes)


def _external_service_flags(db: Session) -> dict[str, bool]:
    rows = db.execute(
        select(ExternalMcpService.id, ExternalMcpService.allow_assistant).where(
            ExternalMcpService.deleted_at.is_(None)
        )
    ).all()
    return {str(service_id): bool(allow_assistant) for service_id, allow_assistant in rows}


def _external_resolved_tools(
    db: Session,
    permissions: set[str],
    policy: CapabilityPolicy,
    *,
    include_offline: bool = True,
) -> list[ResolvedTool]:
    if not policy.allow_external_mcp or not _has_external_permission(permissions):
        return []
    flags = _external_service_flags(db)
    rows = external_mcp.catalog(db, include_offline=include_offline)
    result: list[ResolvedTool] = []
    for row in rows:
        cid = str(row["capability_id"])
        service_id = cid[len(external_mcp.PREFIX) :]
        if not flags.get(service_id, True):
            continue
        if not capability_permits(permissions, cid, policy=policy):
            continue
        is_online = row.get("status") == "enabled"
        service_name = str(row.get("name") or cid)
        for item in row.get("tools") or []:
            timeout_raw = int(item.get("timeout_seconds") or 20)
            timeout_val = max(30, min(timeout_raw + 15, MAX_EXTERNAL_TIMEOUT_SECONDS))
            tool_def = McpToolDef(
                name=str(item["name"]),
                description=str(item.get("description") or ""),
                input_schema=dict(item.get("input_schema") or {}),
                operation=str(item.get("operation") or ""),
                returns=str(item.get("returns") or ""),
            )
            result.append(
                ResolvedTool(
                    capability_id=cid,
                    capability_name=service_name,
                    tool=tool_def,
                    source="external",
                    online=is_online,
                    side_effects=bool(item.get("side_effects", True)),
                    timeout_seconds=timeout_val,
                    input_files=list(item.get("input_files") or []),
                    service_id=service_id,
                )
            )
    return result


def authorized_resolved_tools(
    permissions: set[str],
    *,
    db: Session | None = None,
    include_offline: bool = True,
) -> list[ResolvedTool]:
    ensure_defaults()
    own = db is None
    session = db or get_session_factory()()
    try:
        policy = load_policy(session)
        items: list[ResolvedTool] = []
        for capability_id, tool in list_tool_defs(only_enabled=True):
            if not capability_permits(permissions, capability_id, policy=policy):
                continue
            provider = get_provider(capability_id)
            cap_name = provider.spec.name if provider is not None else capability_id
            items.append(
                ResolvedTool(
                    capability_id=capability_id,
                    capability_name=cap_name,
                    tool=tool,
                    source="builtin",
                    online=True,
                    side_effects=None,
                    timeout_seconds=DEFAULT_MCP_TIMEOUT_SECONDS,
                )
            )
        items.extend(
            _external_resolved_tools(session, permissions, policy, include_offline=include_offline)
        )
        return items
    finally:
        if own:
            session.close()


def authorized_tool_defs(permissions: set[str]) -> list[tuple[str, McpToolDef]]:
    return [
        (entry.capability_id, entry.tool)
        for entry in authorized_resolved_tools(permissions, include_offline=True)
    ]


def find_authorized_resolved_tool(
    permissions: set[str], tool_name: str, *, db: Session | None = None
) -> ResolvedTool | None:
    for entry in authorized_resolved_tools(permissions, db=db, include_offline=True):
        if entry.tool.name == tool_name:
            return entry
    return None


def find_authorized_tool(permissions: set[str], tool_name: str) -> tuple[str, McpToolDef] | None:
    found = find_authorized_resolved_tool(permissions, tool_name)
    if found is None:
        return None
    return found.capability_id, found.tool


def _score_tool(query: str, entry: ResolvedTool) -> int:
    lowered = (query or "").strip().lower()
    if not lowered:
        return 10
    haystack = " ".join(
        [
            entry.capability_id,
            entry.capability_name,
            entry.tool.name,
            entry.tool.resolved_operation(),
            entry.tool.description,
            "外部 sdk external" if entry.source == "external" else "",
        ]
    ).lower()
    score = 0
    if lowered in haystack:
        score += 30
    tokens = re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", lowered)
    if not tokens:
        return score
    matched_tokens = 0
    for token in tokens:
        if token in haystack:
            score += 10
            matched_tokens += 1
        elif len(token) >= 2:
            bigram_hits = 0
            for idx in range(len(token) - 1):
                if token[idx : idx + 2] in haystack:
                    bigram_hits += 1
            if bigram_hits:
                score += bigram_hits * 3
    if matched_tokens == len(tokens):
        score += 15
    if entry.online:
        score += 2
    return score


def _describe_entry(entry: ResolvedTool) -> dict[str, Any]:
    schema = entry.tool.input_schema
    hint = ""
    if entry.source == "external" and entry.input_files:
        fields = [spec["field"] for spec in entry.input_files if isinstance(spec, dict) and spec.get("field")]
        hint = (
            f"支持直接传当前会话的 attachment_id 作为 input_files（字段：{', '.join(fields)}），"
            "无需手写 Base64。"
        )
    elif entry.tool.name in {"deepseek_ocr", "deepseek_asr", "docparse_convert"}:
        hint = "支持直接传 attachment_id（当前会话的附件 id），后端会自动读取文件内容并转换，无需手写 Base64。"
    payload: dict[str, Any] = {
        "tool": entry.tool.name,
        "capability": entry.capability_id,
        "capability_name": entry.capability_name,
        "operation": entry.tool.resolved_operation(),
        "description": entry.tool.description,
        "input_schema": schema,
        "returns": entry.tool.returns,
        "source": entry.source,
        "online": entry.online,
        "timeout_seconds": entry.timeout_seconds,
        "access": tool_access(
            entry.tool.name,
            is_external=entry.source == "external",
            side_effects=entry.side_effects,
        ),
    }
    if hint:
        payload["attachment_hint"] = hint
    return payload


def search_tools(
    permissions: set[str],
    query: str,
    capability: str = "",
    limit: int = 8,
    *,
    include_schema: bool = False,
) -> list[dict[str, Any]]:
    capability = str(capability or "").strip()
    scored: list[tuple[int, ResolvedTool]] = []
    for entry in authorized_resolved_tools(permissions, include_offline=True):
        if capability and entry.capability_id != capability:
            continue
        score = _score_tool(query, entry)
        if score > 0 or not (query or "").strip():
            scored.append((score, entry))
    scored.sort(key=lambda pair: (-pair[0], not pair[1].online, pair[1].tool.name))
    top = [entry for _score, entry in scored[: max(1, min(int(limit or 8), 20))]]
    items: list[dict[str, Any]] = []
    inline_schema = include_schema and len(top) <= 5
    for entry in top:
        if inline_schema:
            items.append(_describe_entry(entry))
            continue
        item: dict[str, Any] = {
            "tool": entry.tool.name,
            "capability": entry.capability_id,
            "capability_name": entry.capability_name,
            "operation": entry.tool.resolved_operation(),
            "description": entry.tool.description[:240],
            "source": entry.source,
            "online": entry.online,
            "access": tool_access(
                entry.tool.name,
                is_external=entry.source == "external",
                side_effects=entry.side_effects,
            ),
        }
        if entry.input_files:
            item["accepts_files"] = [spec["field"] for spec in entry.input_files if isinstance(spec, dict) and spec.get("field")]
        items.append(item)
    return items


def describe_tools(permissions: set[str], names: list[str]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    missing: list[str] = []
    for name in names[:5]:
        found = find_authorized_resolved_tool(permissions, name)
        if found is None:
            missing.append(name)
            continue
        items.append(_describe_entry(found))
    return {"items": items, "missing": missing}


def capability_index_lines(permissions: set[str], *, db: Session | None = None) -> str:
    """生成注入系统提示词的极简能力索引表，每个能力或外部 SDK 服务仅占一行。"""
    entries = authorized_resolved_tools(permissions, db=db, include_offline=True)
    if not entries:
        return ""
    grouped: dict[str, dict[str, Any]] = {}
    for entry in entries:
        bucket = grouped.setdefault(
            entry.capability_id,
            {
                "name": entry.capability_name,
                "source": entry.source,
                "online": entry.online,
                "tools": [],
            },
        )
        bucket["tools"].append(entry.tool.name)
    lines: list[str] = []
    for cid, info in grouped.items():
        tag = "[外部SDK·在线]" if info["source"] == "external" and info["online"] else (
            "[外部SDK·离线]" if info["source"] == "external" else "[内置]"
        )
        tool_preview = ", ".join(info["tools"][:6])
        if len(info["tools"]) > 6:
            tool_preview += f" 等{len(info['tools'])}个"
        lines.append(f"- {tag} {cid}（{info['name']}）：{tool_preview}")
    return "\n".join(lines)


def _capability_ids(db: Session, permissions: set[str]) -> list[str]:
    ensure_defaults()
    policy = load_policy(db)
    ids = [
        spec.capability_id
        for spec in list_specs(only_enabled=True)
        if capability_permits(permissions, spec.capability_id, policy=policy)
    ]
    if policy.allow_external_mcp and _has_external_permission(permissions):
        flags = _external_service_flags(db)
        for row in external_mcp.catalog(db, include_offline=True):
            cid = str(row["capability_id"])
            service_id = cid[len(external_mcp.PREFIX) :]
            if flags.get(service_id, True) and capability_permits(permissions, cid, policy=policy):
                ids.append(cid)
    return sorted(set(ids))


def _load_key(db: Session, key_id: int | None) -> McpKey | None:
    if key_id is None:
        return None
    return db.scalar(select(McpKey).where(McpKey.id == key_id).options(selectinload(McpKey.capabilities)))


def get_assistant_key(db: Session, admin_id: int, permissions: set[str], *, attempts: int = 2) -> McpKey:
    """取当前管理员的隐藏助手 Key；能力白名单按当前权限与设置同步。"""

    desired = set(_capability_ids(db, permissions))
    if not desired:
        raise CapabilityError(
            "当前账号没有可用的 MCP 能力权限", status_code=403, error_type="permission_error"
        )
    identity = db.scalar(select(AssistantIdentity).where(AssistantIdentity.admin_id == admin_id))
    key = _load_key(db, identity.mcp_key_id) if identity is not None else None
    if key is None:
        try:
            key, _plaintext = create_mcp_key_record(db, ASSISTANT_KEY_NAME, sorted(desired))
            key.status = "active"
            if identity is None:
                db.add(AssistantIdentity(admin_id=admin_id, mcp_key_id=key.id))
            else:
                identity.mcp_key_id = key.id
            db.flush()
        except IntegrityError:
            db.rollback()
            if attempts > 1:
                return get_assistant_key(db, admin_id, permissions, attempts=attempts - 1)
            raise
        return _load_key(db, key.id) or key

    if key.status != "active":
        key.status = "active"
    existing = {item.capability_id for item in key.capabilities}
    if existing != desired:
        replace_mcp_key_capabilities(db, key, sorted(desired))
        db.flush()
        key = _load_key(db, key.id) or key
    return key


def _record_failure(
    db: Session,
    key: McpKey,
    tool_name: str,
    payload: dict[str, Any],
    error: CapabilityError,
    started: float,
) -> None:
    resolved = resolve_tool(tool_name) or external_mcp.split_tool(tool_name)
    if resolved is None:
        return
    capability_id, operation = resolved
    redact = capability_id.startswith(external_mcp.PREFIX) or capability_id in DEEPSEEK_MEDIA_CAPABILITIES
    try:
        record_mcp_call(
            db,
            mcp_key=key,
            capability_id=capability_id,
            operation=operation,
            success=False,
            latency_ms=int((time.perf_counter() - started) * 1000),
            error_message=error.message,
            error_type=error.error_type,
            http_status=error.status_code,
            request_body=None if redact else payload,
        )
        db.commit()
    except Exception:  # noqa: BLE001 - 审计写入失败不能覆盖原始错误
        db.rollback()


def _resolve_external_attachment_value(
    db: Session,
    *,
    admin_id: int,
    service_id: str,
    mcp_key_id: int,
    value: Any,
) -> Any:
    if isinstance(value, str) and get_owned_attachment(db, admin_id, value) is not None:
        bound_id = bind_attachment_as_external_input(
            db,
            admin_id=admin_id,
            attachment_id=value,
            service_id=service_id,
            mcp_key_id=mcp_key_id,
        )
        if bound_id:
            return bound_id
    if isinstance(value, dict):
        att_id = value.get("attachment_id")
        if isinstance(att_id, str) and att_id.strip():
            bound_id = bind_attachment_as_external_input(
                db,
                admin_id=admin_id,
                attachment_id=att_id.strip(),
                service_id=service_id,
                mcp_key_id=mcp_key_id,
            )
            if bound_id:
                return bound_id
    if isinstance(value, list):
        return [
            _resolve_external_attachment_value(
                db,
                admin_id=admin_id,
                service_id=service_id,
                mcp_key_id=mcp_key_id,
                value=item,
            )
            for item in value
        ]
    return value


def _prepare_attachment_payload(
    db: Session,
    *,
    admin_id: int,
    mcp_key_id: int,
    entry: ResolvedTool,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """将助手会话中的 attachment_id 透明转换为各能力所需的输入格式。"""
    args = dict(payload)

    # 1. 外部 SDK input_files（零 Base64 转绑为 ExternalMcpInputFile）
    if entry.source == "external" and entry.input_files:
        specs = entry.input_files
        raw_files = args.get("input_files")
        if raw_files is None and "attachment_id" in args and len(specs) == 1:
            att_id = args.pop("attachment_id")
            raw_files = {specs[0]["field"]: att_id}
        if isinstance(raw_files, dict):
            args["input_files"] = {
                k: _resolve_external_attachment_value(
                    db,
                    admin_id=admin_id,
                    service_id=entry.service_id,
                    mcp_key_id=mcp_key_id,
                    value=v,
                )
                for k, v in raw_files.items()
            }
        elif raw_files is not None:
            args["input_files"] = _resolve_external_attachment_value(
                db,
                admin_id=admin_id,
                service_id=entry.service_id,
                mcp_key_id=mcp_key_id,
                value=raw_files,
            )
        # 也支持单文件工具直接把 attachment_id 写在字段名上
        if len(specs) == 1:
            only_field = specs[0]["field"]
            if only_field in args and isinstance(args[only_field], str | list):
                args[only_field] = _resolve_external_attachment_value(
                    db,
                    admin_id=admin_id,
                    service_id=entry.service_id,
                    mcp_key_id=mcp_key_id,
                    value=args[only_field],
                )
        return args

    # 2. 内置文件类 MCP 工具：支持 attachment_id 简写
    att_id = args.pop("attachment_id", None)
    if not isinstance(att_id, str) or not att_id.strip():
        return args
    att_id = att_id.strip()

    if entry.tool.name == "deepseek_ocr":
        filename, _ctype, raw = read_attachment_bytes(db, admin_id=admin_id, attachment_id=att_id, max_bytes=8 * 1024 * 1024)
        args.setdefault("filename", filename)
        args["file_base64"] = base64.b64encode(raw).decode("ascii")
    elif entry.tool.name == "deepseek_asr":
        _filename, _ctype, raw = read_attachment_bytes(db, admin_id=admin_id, attachment_id=att_id, max_bytes=8 * 1024 * 1024)
        # deepseek_asr 严格校验 set(payload) == {"audio_base64"}（additionalProperties=False），
        # 不能附带 format 等额外字段，否则会触发 400 "请提供 audio_base64 音频文件"
        return {"audio_base64": base64.b64encode(raw).decode("ascii")}
    elif entry.tool.name == "docparse_convert":
        filename, _ctype, raw = read_attachment_bytes(db, admin_id=admin_id, attachment_id=att_id, max_bytes=20 * 1024 * 1024)
        args.setdefault("filename", filename)
        args["content_base64"] = base64.b64encode(raw).decode("ascii")
    return args


def _save_tts_audio_attachment(
    db: Session,
    *,
    admin_id: int,
    conversation_id: str,
    result: dict[str, Any],
) -> dict[str, Any]:
    encoded = result.get("audio_base64")
    if not isinstance(encoded, str) or not encoded:
        return result
    try:
        raw = base64.b64decode(encoded)
    except Exception:  # noqa: BLE001
        return result
    fmt = str(result.get("format") or "wav").lower()
    ctype = str(result.get("content_type") or ("audio/wav" if fmt == "wav" else "audio/pcm"))
    att_id = secrets.token_hex(16)
    dest = attachment_file_path(att_id)
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest.write_bytes(raw)
    row = AssistantAttachment(
        id=att_id,
        admin_id=admin_id,
        conversation_id=conversation_id or None,
        filename=f"speech.{fmt}",
        content_type=ctype,
        size_bytes=len(raw),
        sha256="",
        source="tool",
        meta_json="{}",
        expires_at=utcnow() + ATTACHMENT_TTL,
    )
    db.add(row)
    db.flush()
    info = attachment_payload(row)
    cleaned = {k: v for k, v in result.items() if k != "audio_base64"}
    cleaned["attachment_id"] = info["id"]
    cleaned["audio_url"] = info["download_url"]
    cleaned["artifacts"] = [
        {
            "artifact_id": info["id"],
            "attachment_id": info["id"],
            "filename": info["filename"],
            "content_type": info["content_type"],
            "size_bytes": info["size_bytes"],
            "download_url": info["download_url"],
            "force_download_url": info["force_download_url"],
            "expires_at": info["expires_at"],
        }
    ]
    return cleaned


async def invoke_as_assistant(
    db: Session,
    *,
    admin_id: int,
    permissions: set[str],
    tool_name: str,
    payload: dict[str, Any],
    conversation_id: str = "",
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    entry = find_authorized_resolved_tool(permissions, tool_name, db=db)
    if entry is None:
        raise CapabilityError("当前账号没有权限调用该 MCP 工具", status_code=403, error_type="permission_error")
    if entry.source == "external" and not entry.online:
        raise CapabilityError(
            f"外部 SDK 服务「{entry.capability_name}」当前离线，请先启动对应 Worker 实例后再试",
            status_code=503,
            error_type="service_offline",
        )
    key = get_assistant_key(db, admin_id, permissions)
    try:
        prepared_payload = _prepare_attachment_payload(
            db,
            admin_id=admin_id,
            mcp_key_id=key.id,
            entry=entry,
            payload=payload,
        )
    except ValueError as error:
        raise CapabilityError(str(error), status_code=422, error_type="invalid_request") from error
    # 先落库隐藏 Key 与已绑定输入文件：调用失败回滚时不能把 Key 一起回滚掉
    db.commit()
    try:
        raw_result = await invoke_tool(
            db,
            mcp_key=key,
            tool_name=tool_name,
            payload=prepared_payload,
            system=True,
            on_progress=on_progress,
        )
        if isinstance(raw_result, ArtifactResult):
            artifacts = list(raw_result.artifacts)
            enriched_artifacts: list[dict[str, Any]] = []
            for artifact in artifacts:
                item = dict(artifact)
                if conversation_id:
                    ref = register_external_artifact_ref(
                        db,
                        admin_id=admin_id,
                        conversation_id=conversation_id,
                        artifact=item,
                    )
                    if ref is not None:
                        item["attachment_id"] = ref["id"]
                enriched_artifacts.append(item)
            result: dict[str, Any] = {
                "result": dict(raw_result),
                "artifacts": enriched_artifacts,
            }
        else:
            result = raw_result
            if tool_name == "deepseek_tts" and isinstance(result, dict) and result.get("audio_base64"):
                result = _save_tts_audio_attachment(
                    db,
                    admin_id=admin_id,
                    conversation_id=conversation_id,
                    result=result,
                )
        db.commit()
        return result
    except CapabilityError as error:
        db.rollback()
        _record_failure(db, key, tool_name, payload, error, started)
        raise
    except Exception as error:  # noqa: BLE001
        db.rollback()
        normalized = CapabilityError(str(error), status_code=500, error_type="internal_error")
        _record_failure(db, key, tool_name, payload, normalized, started)
        raise normalized from error


async def invoke_for_admin(
    db: Session,
    *,
    admin: Admin,
    tool_name: str,
    payload: dict[str, Any],
    conversation_id: str = "",
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """审批通过后再校验一次权限并执行，避免审批期间角色被降权。"""

    permissions = permissions_for_admin(db, admin)
    if find_authorized_resolved_tool(permissions, tool_name, db=db) is None:
        raise CapabilityError(
            "当前账号没有权限调用该 MCP 工具", status_code=403, error_type="permission_error"
        )
    return await invoke_as_assistant(
        db,
        admin_id=int(admin.id),
        permissions=permissions,
        tool_name=tool_name,
        payload=payload,
        conversation_id=conversation_id,
        on_progress=on_progress,
    )
