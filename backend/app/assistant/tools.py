from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

from sqlalchemy.exc import OperationalError

from app.assistant.api_catalog import (
    ApiOperation,
    build_catalog,
    catalog_payload,
    describe_operation,
    get_operation,
    normalize_navigation_path,
    page_directory,
    search_operations,
)
from app.assistant.api_client import execute_api, preview_request, redact_value
from app.assistant.attachments import read_attachment_bytes
from app.assistant.links import rewrite_public_links
from app.assistant.mcp_bridge import (
    describe_tools,
    find_authorized_resolved_tool,
    invoke_as_assistant,
    search_tools,
    tool_access,
)
from app.assistant.outputs import output_store
from app.assistant.sandbox import SANDBOX_DEFAULT_WORKDIR, SandboxError, sandbox_manager
from app.assistant.skills_bridge import fuzzy_search_disclosed_skills, read_disclosed_skill
from app.assistant.store import approval_payload, create_approval, settings_row
from app.capabilities.base import CapabilityError
from app.db import get_session_factory
from app.services.permission_guard import has_permission, required_codes

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]

API_SEARCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "api_search",
        "description": (
            "搜索站点后台接口。按用户意图传入简短关键词（如 抖音、站点、生成、知识库、日志、外部服务），"
            "返回接口 id、方法、路径、说明、是否只读、是否需要审批。"
            "需要调用接口时先搜索，再 api_describe 看参数，最后 api_call。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词，支持中文或英文"},
                "category": {"type": "string", "description": "可选分类，如 douyin / sites / generation"},
                "read_only": {"type": "boolean", "description": "只返回只读接口"},
                "limit": {"type": "integer", "description": "返回数量，1-20，默认 8", "default": 8},
            },
            "required": ["query"],
        },
    },
}

API_DESCRIBE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "api_describe",
        "description": (
            "读取接口的完整参数、请求体 schema 和示例。参数：api_ids 是 api_search 返回的 id 数组，最多 5 个。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "api_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "api_search 返回的接口 id，如 GET /api/admin/mcp/douyin/jobs",
                }
            },
            "required": ["api_ids"],
        },
    },
}

API_CALL_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "api_call",
        "description": (
            "调用站点接口。只读接口直接执行；写操作会先创建审批，由用户确认后才执行。"
            "路径参数放 path_params，查询参数放 query，JSON 请求体放 body。"
            "若接口支持文件上传（multipart_field 不为空），可传入当前会话的 attachment_id。"
            "写操作请填写 reason，说明为什么要执行，方便用户审批。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "api_id": {"type": "string", "description": "api_search 返回的接口 id"},
                "path_params": {"type": "object", "description": "路径参数，如 {\"site_id\": \"abc\"}"},
                "query": {"type": "object", "description": "查询参数"},
                "body": {"type": "object", "description": "JSON 请求体或附带表单字段"},
                "attachment_id": {"type": "string", "description": "可选，当前会话的附件 id，用于支持上传文件的接口"},
                "reason": {"type": "string", "description": "写操作给用户看的执行原因"},
            },
            "required": ["api_id"],
        },
    },
}

MCP_SEARCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "mcp_search",
        "description": (
            "搜索 MCP 广场内置能力与外部 SDK 服务工具。助手可直接调用这些能力，不需要用户配置 MCP Key。"
            "传入 include_schema=true 可在命中 <=3 个工具时直接返回完整入参 schema，减少调用轮次。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词，支持中文或英文，留空列出全部"},
                "capability": {"type": "string", "description": "可选，限定能力 id，如 image_gen 或 ext_xxxx"},
                "include_schema": {"type": "boolean", "description": "结果 <=3 个时直接附带完整 input_schema", "default": False},
                "limit": {"type": "integer", "description": "返回数量，1-20，默认 8", "default": 8},
            },
            "required": ["query"],
        },
    },
}

MCP_DESCRIBE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "mcp_describe",
        "description": "读取 MCP 或外部 SDK 工具的完整入参、返回结构、超时时间与是否需要审批。tool_names 来自 mcp_search，最多 5 个。",
        "parameters": {
            "type": "object",
            "properties": {
                "tool_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "mcp_search 返回的工具名，如 image_generate 或 ext_xxx_run",
                }
            },
            "required": ["tool_names"],
        },
    },
}

MCP_CALL_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "mcp_call",
        "description": (
            "调用 MCP 广场或外部 SDK 工具。只读及内置创建类操作直接执行；破坏性操作及 side_effects=true 的外部 SDK 工具会先生成审批。"
            "支持文件的工具（外部 SDK input_files、deepseek_ocr、deepseek_asr、docparse_convert）可直接传会话 attachment_id。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string", "description": "mcp_search 或能力索引中的工具名"},
                "arguments": {"type": "object", "description": "工具入参，按 mcp_describe 的 input_schema 填写"},
                "reason": {"type": "string", "description": "需要审批的操作给用户看的执行原因"},
            },
            "required": ["tool_name"],
        },
    },
}

TASK_WAIT_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "task_wait",
        "description": (
            "在服务端自动轮询等待异步任务完成并汇报进度，完成后直接返回结果。"
            "支持 kind: douyin（抖音下载）、generation（图片/视频生成）、docparse（文档解析）、offline（离线下载）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["douyin", "generation", "docparse", "offline"],
                    "description": "异步任务类型",
                },
                "task_id": {"type": "string", "description": "任务 id / job_id"},
                "timeout_seconds": {
                    "type": "integer",
                    "description": "最长等待秒数，5-120，默认 45",
                    "default": 45,
                },
            },
            "required": ["kind", "task_id"],
        },
    },
}

READ_OUTPUT_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_output",
        "description": (
            "分页读取或关键词检索被截断的大体积工具输出。当之前的工具结果包含 output_id 时使用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "output_id": {"type": "string", "description": "截断提示中返回的 output_id"},
                "offset": {"type": "integer", "description": "起始字符偏移，默认 0", "default": 0},
                "limit": {"type": "integer", "description": "读取字符数，200-12000，默认 4000", "default": 4000},
                "grep": {"type": "string", "description": "可选，按关键词筛选匹配行"},
            },
            "required": ["output_id"],
        },
    },
}

SKILL_SEARCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "skill_search",
        "description": "在当前会话已由用户按需披露的 Skills 范围内搜索匹配技能（未披露的 Skill 不可见）。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词，支持中文或英文，留空列出已披露技能"},
                "category": {"type": "string", "description": "可选分类名"},
                "limit": {"type": "integer", "description": "返回数量，1-20，默认 8", "default": 8},
            },
            "required": ["query"],
        },
    },
}

SKILL_READ_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "skill_read",
        "description": "读取当前会话已由用户披露的某个 Skill 的 SKILL.md 或指定参考文件内容。",
        "parameters": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "已披露的 skill slug（推荐）"},
                "skill_id": {"type": "integer", "description": "或者传入已披露的 skill id"},
                "file_path": {"type": "string", "description": "可选，默认读取 SKILL.md"},
            },
        },
    },
}

UI_NAVIGATE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "ui_navigate",
        "description": (
            "在管理后台打开一个页面。用户说「打开 MCP 广场」「带我去抖音下载」时调用。"
            "只能跳转站内管理页面，path 必须以 / 开头，可附带查询参数。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "站内路径，优先从系统提示中的可用页面目录选择，可带 ?key=value"},
                "title": {"type": "string", "description": "可选页面名称，用于提示"},
            },
            "required": ["path"],
        },
    },
}

SANDBOX_EXEC_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "sandbox_exec",
        "description": (
            "在当前会话专属的隔离 Linux Docker 沙箱内执行 bash 命令（非 root、只读根文件系统、独立内存工作区）。"
            "会话附件会自动同步到 /workspace/inputs/（清单见 /workspace/inputs/_manifest.json），"
            "已披露的 Skills 同步到 /workspace/skills/，预装 Python 3.11（pandas/openpyxl/pillow/pypdf/python-docx/matplotlib）、"
            "ffmpeg、jq、zip/unzip、pdftotext 等工具。产出文件建议写入 /workspace/outputs/ 后用 sandbox_export 导出。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的 bash 命令或脚本"},
                "workdir": {
                    "type": "string",
                    "description": "工作目录，必须位于 /workspace 内，默认 /workspace/work",
                    "default": "/workspace/work",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "超时秒数（5-180），默认 60",
                    "default": 60,
                },
                "reason": {
                    "type": "string",
                    "description": "简述本命令的目的（展示在终端卡片与审批摘要中）",
                },
            },
            "required": ["command"],
        },
    },
}

SANDBOX_EXPORT_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "sandbox_export",
        "description": (
            "将沙箱容器 /workspace 内的文件导出为当前会话的附件，返回 attachment_id 与下载链接。"
            "导出后既会直接展示给用户下载/预览，也可把 attachment_id 传入 mcp_call 或 api_call 继续处理。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "沙箱内的文件路径，如 /workspace/outputs/speech.wav",
                },
                "filename": {
                    "type": "string",
                    "description": "可选，导出展示用的文件名",
                },
            },
            "required": ["path"],
        },
    },
}

TOOL_DEFS = [
    API_SEARCH_TOOL,
    API_DESCRIBE_TOOL,
    API_CALL_TOOL,
    MCP_SEARCH_TOOL,
    MCP_DESCRIBE_TOOL,
    MCP_CALL_TOOL,
    TASK_WAIT_TOOL,
    READ_OUTPUT_TOOL,
    SKILL_SEARCH_TOOL,
    SKILL_READ_TOOL,
    UI_NAVIGATE_TOOL,
]

READ_ONLY_META_TOOLS = frozenset(
    {
        "api_search",
        "api_describe",
        "mcp_search",
        "mcp_describe",
        "read_output",
        "skill_search",
        "skill_read",
        "task_wait",
    }
)

_DROP_KEYS = frozenset(
    {
        "content_base64",
        "archive_base64",
        "image_base64",
        "file_base64",
        "audio_base64",
        "api_key",
        "api_key_encrypted",
        "password",
        "secret",
        "access_token",
        "refresh_token",
    }
)
_MAX_STRING = 2400
_MAX_LIST = 12
_MAX_RESULT_CHARS = 24000
_MAX_LLM_CHARS = 8000
_MCP_CALL_TIMEOUT_SECONDS = 120


def build_tool_defs(
    *,
    has_disclosed_skills: bool = True,
    sandbox_enabled: bool = False,
) -> list[dict[str, Any]]:
    tools = [
        dict(tool)
        for tool in TOOL_DEFS
        if has_disclosed_skills or tool["function"]["name"] not in {"skill_search", "skill_read"}
    ]
    if sandbox_enabled:
        tools.append(dict(SANDBOX_EXEC_TOOL))
        tools.append(dict(SANDBOX_EXPORT_TOOL))
    return tools


def _compact(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "…"
    if isinstance(value, str):
        if len(value) > _MAX_STRING:
            return value[:_MAX_STRING] + f"…[截断 {len(value) - _MAX_STRING} 字]"
        return value
    if isinstance(value, list):
        items = [_compact(item, depth + 1) for item in value[:_MAX_LIST]]
        if len(value) > _MAX_LIST:
            items.append(f"…共 {len(value)} 项")
        return items
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key in _DROP_KEYS:
                result[key] = "***"
                continue
            result[str(key)] = _compact(item, depth + 1)
        return result
    return value


def compact_result(result: Any) -> Any:
    return _compact(result)


def result_json(result: Any) -> str:
    raw = json.dumps(compact_result(result), ensure_ascii=False, default=str)
    if len(raw) > _MAX_RESULT_CHARS:
        return raw[:_MAX_RESULT_CHARS] + "…[结果过大已截断]"
    return raw


def llm_result(
    result: Any,
    *,
    admin_id: int | None = None,
    conversation_id: str = "",
    tool_name: str = "",
    untrusted: bool = False,
    raw_full: Any = None,
) -> str:
    full_text = json.dumps(raw_full if raw_full is not None else result, ensure_ascii=False, default=str)
    raw = result_json(result)
    stashed_id = ""
    if len(full_text) > _MAX_LLM_CHARS and admin_id is not None:
        stashed_id = output_store.put(
            admin_id=admin_id,
            conversation_id=conversation_id,
            tool_name=tool_name,
            text=full_text,
        )
    if len(raw) > _MAX_LLM_CHARS:
        suffix = (
            f"…[结果过长已截断，完整内容 {len(full_text)} 字符已暂存为 {stashed_id}，请用 read_output 读取]"
            if stashed_id
            else "…[结果过大已截断]"
        )
        raw = raw[:_MAX_LLM_CHARS] + suffix
    elif stashed_id:
        raw = f"{raw}\n[提示：原始完整内容共 {len(full_text)} 字符，已暂存为 {stashed_id}，可用 read_output 读取未截断部分]"
    if untrusted:
        return f"<untrusted_tool_output source=\"{tool_name}\">\n{raw}\n</untrusted_tool_output>"
    return raw


def _allowed(operation: ApiOperation, permissions: set[str]) -> bool:
    codes = required_codes(operation.method, operation.path)
    if not codes:
        return True
    return any(has_permission(permissions, code) for code in codes)


def invalidate_keys_for_path(path: str) -> list[str]:
    mapping = (
        ("/api/admin/accounts", "accounts"),
        ("/api/admin/keys", "keys"),
        ("/api/admin/roles", "roles"),
        ("/api/admin/users", "users"),
        ("/api/admin/mcp/external-services", "mcp-external"),
        ("/api/admin/mcp/keys", "mcp-keys"),
        ("/api/admin/mcp/douyin", "mcp-douyin"),
        ("/api/admin/mcp/sites", "mcp-sites"),
        ("/api/admin/mcp/diagrams", "mcp-diagrams"),
        ("/api/admin/mcp/knowledge", "mcp-knowledge"),
        ("/api/admin/mcp/docparse", "mcp-docparse"),
        ("/api/admin/generation", "generation"),
        ("/api/admin/info", "info"),
        ("/api/admin/skills", "skills"),
        ("/api/admin/jobs", "jobs"),
        ("/api/admin/offline", "offline"),
        ("/api/admin/security", "security"),
    )
    for prefix, key in mapping:
        if path == prefix or path.startswith(prefix + "/"):
            return [key]
    return []


def invalidate_keys_for_mcp(capability_id: str) -> list[str]:
    if capability_id.startswith("ext_"):
        return ["mcp-external", "mcp-calls"]
    mapping = {
        "douyin": ["mcp-douyin", "mcp-calls"],
        "site": ["mcp-sites", "mcp-calls"],
        "diagram": ["mcp-diagrams", "mcp-calls"],
        "knowledge": ["mcp-knowledge", "mcp-calls"],
        "docparse": ["mcp-docparse", "mcp-calls"],
        "image_gen": ["generation", "mcp-calls"],
        "video_gen": ["generation", "mcp-calls"],
        "info": ["info", "mcp-calls"],
    }
    return mapping.get(capability_id, ["mcp-calls"])


def is_tool_call_read_only(
    app, permissions: set[str], name: str, arguments: dict[str, Any]
) -> bool:
    if name in READ_ONLY_META_TOOLS:
        return True
    if name == "api_call":
        api_id = str(arguments.get("api_id") or "").strip()
        operation = get_operation(app, api_id) if api_id else None
        return bool(operation and operation.read_only)
    if name == "mcp_call":
        tool_name = str(arguments.get("tool_name") or "").strip()
        entry = find_authorized_resolved_tool(permissions, tool_name) if tool_name else None
        if entry is None:
            return True
        access = tool_access(
            tool_name,
            is_external=entry.source == "external",
            side_effects=entry.side_effects,
        )
        return access == "read"
    return False


def _summary_from_result(operation: ApiOperation, outcome: dict[str, Any]) -> str:
    if not outcome.get("ok"):
        return f"{operation.summary}失败：{outcome.get('error') or '未知错误'}"
    data = outcome.get("data")
    if isinstance(data, dict):
        if isinstance(data.get("items"), list):
            return f"{operation.summary} · {len(data['items'])} 项"
        if isinstance(data.get("total"), int):
            return f"{operation.summary} · 共 {data['total']} 条"
        for key in ("id", "job_id", "site_id", "key_id"):
            if data.get(key):
                return f"{operation.summary} · {data[key]}"
    return operation.summary


def _missing_required(operation: ApiOperation, query: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for parameter in operation.parameters:
        if not parameter.get("required") or parameter.get("in") not in {"path", "query"}:
            continue
        name = str(parameter.get("name") or "")
        if not name:
            continue
        if parameter.get("in") == "path":
            continue
        value = query.get(name)
        if value is None or value == "":
            missing.append(name)
    return missing


def _path_missing(operation: ApiOperation, path_params: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for parameter in operation.parameters:
        if parameter.get("in") != "path":
            continue
        name = str(parameter.get("name") or "")
        if not name:
            continue
        value = path_params.get(name)
        if value is None or value == "":
            missing.append(name)
    return missing


def _create_approval_sync(
    *,
    conversation_id: str,
    admin_id: int,
    tool_call_id: str,
    operation: Any,
    path_params: dict[str, Any],
    query: dict[str, Any],
    body: Any,
    reason: str,
) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(3):
        session = get_session_factory()()
        try:
            row = create_approval(
                session,
                conversation_id=conversation_id,
                admin_id=admin_id,
                tool_call_id=tool_call_id,
                operation=operation,
                path_params=path_params,
                query=query,
                body=body,
                reason=reason,
            )
            session.commit()
            return approval_payload(row)
        except OperationalError as error:
            session.rollback()
            last_error = error
            if attempt < 2:
                time.sleep(0.25 * (attempt + 1))
        finally:
            session.close()
    raise last_error or RuntimeError("创建审批失败")


def _sandbox_policy_sync() -> tuple[bool, bool, bool]:
    session = get_session_factory()()
    try:
        row = settings_row(session, create=False)
        if row is None:
            return False, False, False
        return (
            bool(getattr(row, "allow_sandbox", False)),
            bool(getattr(row, "sandbox_allow_network", False)),
            bool(getattr(row, "sandbox_require_approval", False)),
        )
    finally:
        session.close()


def _error(name: str, message: str) -> dict[str, Any]:
    return {
        "kind": "result",
        "ok": False,
        "result": None,
        "error": message,
        "summary": f"{name}失败：{message}",
        "latency_ms": 0,
        "approval": None,
        "navigate": None,
    }


async def _invoke_mcp_tool(
    *,
    admin_id: int,
    permissions: set[str],
    tool_name: str,
    arguments: dict[str, Any],
    conversation_id: str = "",
    timeout_seconds: int = _MCP_CALL_TIMEOUT_SECONDS,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    session = get_session_factory()()
    try:
        try:
            return await asyncio.wait_for(
                invoke_as_assistant(
                    session,
                    admin_id=admin_id,
                    permissions=permissions,
                    tool_name=tool_name,
                    payload=arguments,
                    conversation_id=conversation_id,
                    on_progress=on_progress,
                ),
                timeout=max(30, int(timeout_seconds or _MCP_CALL_TIMEOUT_SECONDS)),
            )
        except TimeoutError as error:
            raise CapabilityError(
                "MCP 工具执行超时", status_code=504, error_type="timeout"
            ) from error
    finally:
        session.close()


async def _poll_async_task(
    *,
    app,
    token: str,
    permissions: set[str],
    kind: str,
    task_id: str,
    timeout_seconds: int,
    public_origin: str,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    route_map = {
        "douyin": ("GET /api/admin/mcp/douyin/jobs/{job_id}", "job_id"),
        "generation": ("GET /api/admin/generation/tasks/{task_id}", "task_id"),
        "docparse": ("GET /api/admin/mcp/docparse/jobs/{job_id}", "job_id"),
        "offline": ("GET /api/admin/offline/cache/{item_id}", "item_id"),
    }
    entry = route_map.get(kind)
    if entry is None:
        return {"ok": False, "error": f"不支持的任务类型：{kind}"}
    api_id, param_name = entry
    operation = get_operation(app, api_id)
    if operation is None or not _allowed(operation, permissions):
        return {"ok": False, "error": f"当前账号没有权限查询 {kind} 任务"}

    deadline = time.monotonic() + max(5, min(int(timeout_seconds or 45), 120))
    terminal = {"succeeded", "completed", "ready", "partial", "failed", "cancelled", "violation", "error"}
    attempt = 0
    while True:
        attempt += 1
        outcome = await execute_api(
            app,
            token,
            operation,
            path_params={param_name: task_id},
            timeout_seconds=20.0,
        )
        if not outcome.get("ok"):
            return {"ok": False, "error": outcome.get("error") or "查询任务状态失败"}
        data = rewrite_public_links(outcome.get("data"), public_origin)
        status = str((data or {}).get("status") or "").lower() if isinstance(data, dict) else ""
        if on_progress is not None:
            progress_val = None
            if isinstance(data, dict):
                if isinstance(data.get("progress"), int | float):
                    progress_val = float(data["progress"])
                elif data.get("expected_bytes") and data.get("downloaded_bytes"):
                    progress_val = min(100.0, round(float(data["downloaded_bytes"]) / float(data["expected_bytes"]) * 100.0, 1))
            await on_progress(
                {
                    "progress": progress_val if progress_val is not None else min(95.0, attempt * 10.0),
                    "total": 100.0,
                    "message": f"{kind} 任务状态：{status or '处理中'}",
                }
            )
        if status in terminal:
            return {"ok": True, "completed": True, "status": status, "data": data}
        if time.monotonic() >= deadline:
            return {
                "ok": True,
                "completed": False,
                "status": status or "running",
                "data": data,
                "note": "已达到等待上限，任务仍在后台执行，可稍后再查或点击链接查看。",
            }
        await asyncio.sleep(1.5)


def _search_skills_sync(
    permissions: set[str],
    allowed_slugs: set[str],
    query: str,
    category: str,
    limit: int,
) -> list[dict[str, Any]]:
    session = get_session_factory()()
    try:
        return fuzzy_search_disclosed_skills(
            session,
            permissions,
            allowed_slugs,
            query,
            category=category,
            limit=limit,
        )
    finally:
        session.close()


def _read_skill_sync(
    permissions: set[str],
    allowed_slugs: set[str],
    skill_id: int | None,
    slug: str,
    file_path: str,
) -> dict[str, Any]:
    session = get_session_factory()()
    try:
        return read_disclosed_skill(
            session,
            permissions,
            allowed_slugs,
            skill_id=skill_id,
            slug=slug,
            file_path=file_path,
        )
    finally:
        session.close()


async def execute_tool(
    *,
    app,
    token: str,
    permissions: set[str],
    admin_id: int,
    conversation_id: str,
    tool_call_id: str,
    name: str,
    arguments: dict[str, Any],
    public_origin: str = "",
    on_progress: ProgressCallback | None = None,
    allowed_skill_slugs: set[str] | None = None,
    execution_mode: str = "approval",
) -> dict[str, Any]:
    started = time.perf_counter()
    auto_mode = str(execution_mode or "").strip().lower() == "auto"

    if name == "api_search":
        query = str(arguments.get("query") or "").strip()
        if not query:
            return _error(name, "请提供搜索关键词")
        category = str(arguments.get("category") or "").strip()
        read_only_raw = arguments.get("read_only")
        read_only = bool(read_only_raw) if isinstance(read_only_raw, bool) else None
        try:
            limit = int(arguments.get("limit") or 8)
        except (TypeError, ValueError):
            limit = 8
        operations = [item for item in build_catalog(app) if _allowed(item, permissions)]
        matches = search_operations(
            operations,
            query,
            category=category,
            read_only=read_only,
            limit=limit,
        )
        items = [catalog_payload(item) for item in matches]
        result = {
            "query": query,
            "items": items,
            "total": len(items),
            "hint": "" if items else "没有匹配的接口，换更短的关键词，或先用中文描述功能。",
        }
        return {
            "kind": "result",
            "ok": True,
            "result": result,
            "error": "",
            "summary": f"找到 {len(items)} 个接口",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "api_describe":
        raw_ids = arguments.get("api_ids")
        if isinstance(raw_ids, str):
            ids = [item.strip() for item in raw_ids.split(",") if item.strip()]
        elif isinstance(raw_ids, list):
            ids = [str(item).strip() for item in raw_ids if str(item).strip()]
        else:
            ids = []
        if not ids:
            return _error(name, "请提供 api_ids")
        items: list[dict[str, Any]] = []
        missing: list[str] = []
        for api_id in ids[:5]:
            operation = get_operation(app, api_id)
            if operation is None or not _allowed(operation, permissions):
                missing.append(api_id)
                continue
            items.append(describe_operation(operation))
        result = {"items": items, "missing": missing}
        return {
            "kind": "result",
            "ok": bool(items),
            "result": result,
            "error": "" if items else "没有找到可用接口",
            "summary": f"读取 {len(items)} 个接口定义",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "mcp_search":
        query = str(arguments.get("query") or "").strip()
        capability = str(arguments.get("capability") or "").strip()
        include_schema = bool(arguments.get("include_schema"))
        try:
            limit = int(arguments.get("limit") or 8)
        except (TypeError, ValueError):
            limit = 8
        items = search_tools(
            permissions,
            query,
            capability=capability,
            limit=limit,
            include_schema=include_schema,
        )
        result = {
            "query": query,
            "items": items,
            "total": len(items),
            "hint": "" if items else "没有匹配的 MCP 或外部 SDK 工具，换更短的关键词，或传空关键词查看全部可用工具。",
        }
        return {
            "kind": "result",
            "ok": True,
            "result": result,
            "error": "",
            "summary": f"找到 {len(items)} 个能力工具",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "mcp_describe":
        raw_names = arguments.get("tool_names")
        if isinstance(raw_names, str):
            names = [item.strip() for item in raw_names.split(",") if item.strip()]
        elif isinstance(raw_names, list):
            names = [str(item).strip() for item in raw_names if str(item).strip()]
        else:
            names = []
        if not names:
            return _error(name, "请提供 tool_names")
        result = describe_tools(permissions, names)
        return {
            "kind": "result",
            "ok": bool(result["items"]),
            "result": result,
            "error": "" if result["items"] else "没有找到可用的 MCP 工具",
            "summary": f"读取 {len(result['items'])} 个工具定义",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "mcp_call":
        tool_name = str(arguments.get("tool_name") or "").strip()
        entry = find_authorized_resolved_tool(permissions, tool_name) if tool_name else None
        if entry is None:
            return _error(name, f"没有可用的 MCP 工具：{tool_name or '未提供'}。先用 mcp_search 搜索。")
        if entry.source == "external" and not entry.online:
            return _error(
                name,
                f"外部 SDK 服务「{entry.capability_name}」当前离线，请先启动对应 Worker 实例后再调用。",
            )
        capability_id = entry.capability_id
        tool = entry.tool
        raw_arguments = arguments.get("arguments")
        mcp_arguments = raw_arguments if isinstance(raw_arguments, dict) else {}
        reason = str(arguments.get("reason") or "").strip() or tool.description[:200]
        access = tool_access(
            tool_name,
            is_external=entry.source == "external",
            side_effects=entry.side_effects,
        )

        if access == "approval" and not auto_mode:
            signature = SimpleNamespace(
                id=f"MCP {tool_name}",
                method="MCP",
                path=f"/v1/capabilities/{capability_id}/{tool.resolved_operation()}",
                summary=(
                    f"[{entry.capability_name}] {tool.description}"[:300]
                    if entry.source == "external"
                    else tool.description[:300]
                ),
            )
            try:
                approval = _create_approval_sync(
                    conversation_id=conversation_id,
                    admin_id=admin_id,
                    tool_call_id=tool_call_id,
                    operation=signature,
                    path_params={},
                    query={},
                    body=mcp_arguments,
                    reason=reason,
                )
            except Exception as error:  # noqa: BLE001
                return _error(name, f"创建审批失败：{error}")
            approval["preview"] = {
                "method": "MCP",
                "path": signature.path,
                "query": {},
                "body": redact_value(mcp_arguments),
            }
            return {
                "kind": "approval",
                "ok": True,
                "result": None,
                "error": "",
                "summary": f"等待确认：{tool_name}",
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "approval": approval,
                "navigate": None,
            }

        try:
            call_kwargs: dict[str, Any] = {
                "admin_id": admin_id,
                "permissions": permissions,
                "tool_name": tool_name,
                "arguments": mcp_arguments,
            }
            if conversation_id:
                call_kwargs["conversation_id"] = conversation_id
            if entry.timeout_seconds != _MCP_CALL_TIMEOUT_SECONDS:
                call_kwargs["timeout_seconds"] = entry.timeout_seconds
            if on_progress is not None:
                call_kwargs["on_progress"] = on_progress
            result = await _invoke_mcp_tool(**call_kwargs)
        except CapabilityError as error:
            return _error(name, error.message)
        except Exception as error:  # noqa: BLE001
            return _error(name, str(error))
        result = rewrite_public_links(result, public_origin)
        untrusted = entry.source == "external" or capability_id == "deepseek_web"
        return {
            "kind": "result",
            "ok": True,
            "result": compact_result(result),
            "raw_result": result,
            "untrusted": untrusted,
            "invalidate": invalidate_keys_for_mcp(capability_id) if access != "read" else [],
            "error": "",
            "summary": f"{entry.capability_name} · {tool.resolved_operation()} 完成"
            if entry.source == "external"
            else f"{tool_name} 完成",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "task_wait":
        kind = str(arguments.get("kind") or "").strip().lower()
        task_id = str(arguments.get("task_id") or "").strip()
        if not kind or not task_id:
            return _error(name, "请提供 kind 和 task_id")
        try:
            timeout_val = int(arguments.get("timeout_seconds") or 45)
        except (TypeError, ValueError):
            timeout_val = 45
        polled = await _poll_async_task(
            app=app,
            token=token,
            permissions=permissions,
            kind=kind,
            task_id=task_id,
            timeout_seconds=timeout_val,
            public_origin=public_origin,
            on_progress=on_progress,
        )
        if not polled.get("ok"):
            return _error(name, str(polled.get("error") or "等待任务失败"))
        status = str(polled.get("status") or "")
        return {
            "kind": "result",
            "ok": True,
            "result": compact_result(polled),
            "raw_result": polled,
            "error": "",
            "summary": f"{kind} 任务 {status}" if polled.get("completed") else f"{kind} 任务仍在处理（{status}）",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "read_output":
        output_id = str(arguments.get("output_id") or "").strip()
        if not output_id:
            return _error(name, "请提供 output_id")
        try:
            offset = int(arguments.get("offset") or 0)
            limit = int(arguments.get("limit") or 4000)
        except (TypeError, ValueError):
            offset, limit = 0, 4000
        grep = str(arguments.get("grep") or "")
        data = output_store.read(
            admin_id=admin_id,
            conversation_id=conversation_id,
            output_id=output_id,
            offset=offset,
            limit=limit,
            grep=grep,
        )
        if data is None:
            return _error(name, f"未找到暂存输出 {output_id}（可能已过期）")
        return {
            "kind": "result",
            "ok": True,
            "result": data,
            "raw_result": data,
            "error": "",
            "summary": f"读取暂存输出 · {data.get('returned_chars', data.get('match_count', 0))}",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "skill_search":
        if not has_permission(permissions, "skills:view"):
            return _error(name, "当前账号没有 skills:view 权限")
        disclosed = allowed_skill_slugs or set()
        if not disclosed:
            return _error(name, "当前会话未向助手披露任何 Skill，请先在聊天栏按需选择披露。")
        query = str(arguments.get("query") or "").strip()
        category = str(arguments.get("category") or "").strip()
        try:
            limit = int(arguments.get("limit") or 8)
        except (TypeError, ValueError):
            limit = 8
        items = await asyncio.to_thread(_search_skills_sync, permissions, disclosed, query, category, limit)
        return {
            "kind": "result",
            "ok": True,
            "result": {"query": query, "items": items, "total": len(items)},
            "error": "",
            "summary": f"找到 {len(items)} 个已披露 Skills",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "skill_read":
        if not has_permission(permissions, "skills:view"):
            return _error(name, "当前账号没有 skills:view 权限")
        disclosed = allowed_skill_slugs or set()
        if not disclosed:
            return _error(name, "当前会话未向助手披露任何 Skill，请先在聊天栏按需选择披露。")
        raw_id = arguments.get("skill_id")
        skill_id = int(raw_id) if isinstance(raw_id, int) or (isinstance(raw_id, str) and raw_id.isdigit()) else None
        slug = str(arguments.get("slug") or "").strip()
        file_path = str(arguments.get("file_path") or "").strip()
        if not skill_id and not slug:
            return _error(name, "请提供 slug 或 skill_id")
        try:
            data = await asyncio.to_thread(
                _read_skill_sync, permissions, disclosed, skill_id, slug, file_path
            )
        except Exception as error:  # noqa: BLE001
            return _error(name, str(error))
        return {
            "kind": "result",
            "ok": True,
            "result": compact_result(data),
            "raw_result": data,
            "error": "",
            "summary": f"读取 Skill：{data['name']} ({data['file_path']})",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "sandbox_exec":
        if not has_permission(permissions, "assistant:sandbox"):
            return _error(name, "当前账号没有 assistant:sandbox 权限，无法使用沙箱终端")
        if not sandbox_manager.is_configured():
            return _error(name, "服务端未配置 SANDBOX_DOCKER_URL，沙箱终端不可用")
        allow_sandbox, allow_network, require_approval = await asyncio.to_thread(_sandbox_policy_sync)
        if not allow_sandbox:
            return _error(name, "管理员尚未开启沙箱终端，请在「站点助手 → 设置」中启用")
        command = str(arguments.get("command") or "").strip()
        if not command:
            return _error(name, "请提供要执行的 command 命令")
        workdir = str(arguments.get("workdir") or SANDBOX_DEFAULT_WORKDIR).strip() or SANDBOX_DEFAULT_WORKDIR
        try:
            timeout_val = int(arguments.get("timeout_seconds") or 60)
        except (TypeError, ValueError):
            timeout_val = 60
        reason = str(arguments.get("reason") or "").strip() or f"沙箱执行命令：{command[:80]}"

        if require_approval and not auto_mode:
            pseudo_op = SimpleNamespace(
                id="SANDBOX exec",
                method="EXEC",
                path=workdir,
                summary=f"沙箱执行：{command[:80]}",
                high_risk=False,
            )
            body = {
                "command": command,
                "workdir": workdir,
                "timeout_seconds": timeout_val,
            }
            try:
                approval = _create_approval_sync(
                    conversation_id=conversation_id,
                    admin_id=admin_id,
                    tool_call_id=tool_call_id,
                    operation=pseudo_op,
                    path_params={},
                    query={},
                    body=body,
                    reason=reason,
                )
            except Exception as error:  # noqa: BLE001
                return _error(name, f"创建沙箱审批失败：{error}")
            approval["preview"] = {
                "method": "EXEC",
                "path": workdir,
                "query": {},
                "body": body,
                "high_risk": False,
            }
            return {
                "kind": "approval",
                "ok": True,
                "result": None,
                "error": "",
                "summary": f"等待确认：沙箱执行 {command[:60]}",
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "approval": approval,
                "navigate": None,
            }

        try:
            res = await sandbox_manager.exec_command(
                get_session_factory(),
                conversation_id=conversation_id,
                admin_id=admin_id,
                command=command,
                workdir=workdir,
                timeout_seconds=timeout_val,
                allow_network=allow_network,
                allowed_skill_slugs=allowed_skill_slugs,
                on_progress=on_progress,
            )
        except SandboxError as error:
            return _error(name, str(error))
        except Exception as error:  # noqa: BLE001
            return _error(name, f"沙箱执行异常：{error}")

        res = rewrite_public_links(res, public_origin)
        exit_code = int(res.get("exit_code") or 0)
        timed_out = bool(res.get("timed_out"))
        staged_count = len(res.get("artifacts") or [])
        staged_hint = f" · 已自动暂存 {staged_count} 个产出" if staged_count else ""
        summary = (
            f"沙箱命令超时（{res.get('duration_ms', 0)} ms）"
            if timed_out
            else f"沙箱退出码 {exit_code}{staged_hint} · {command[:48]}"
        )
        return {
            "kind": "result",
            "ok": exit_code == 0 and not timed_out,
            "result": compact_result(res),
            "raw_result": res,
            "error": (
                "命令执行超时"
                if timed_out
                else ("" if exit_code == 0 else f"退出码 {exit_code}")
            ),
            "summary": summary,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "sandbox_export":
        if not has_permission(permissions, "assistant:sandbox"):
            return _error(name, "当前账号没有 assistant:sandbox 权限，无法导出沙箱文件")
        if not sandbox_manager.is_configured():
            return _error(name, "服务端未配置 SANDBOX_DOCKER_URL，沙箱终端不可用")
        allow_sandbox, _allow_network, _require_approval = await asyncio.to_thread(_sandbox_policy_sync)
        if not allow_sandbox:
            return _error(name, "管理员尚未开启沙箱终端，请在「站点助手 → 设置」中启用")
        path = str(arguments.get("path") or "").strip()
        filename = str(arguments.get("filename") or "").strip()
        if not path:
            return _error(name, "请提供沙箱内的文件 path，例如 /workspace/outputs/result.wav")
        try:
            exported = await sandbox_manager.export_file(
                get_session_factory(),
                conversation_id=conversation_id,
                admin_id=admin_id,
                path=path,
                filename=filename,
            )
        except SandboxError as error:
            return _error(name, str(error))
        except Exception as error:  # noqa: BLE001
            return _error(name, f"导出沙箱文件失败：{error}")
        exported = rewrite_public_links(exported, public_origin)
        return {
            "kind": "result",
            "ok": True,
            "result": compact_result(exported),
            "raw_result": exported,
            "error": "",
            "summary": f"导出文件：{exported.get('filename', path)}（{exported.get('size_label', '')}）",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": None,
        }

    if name == "ui_navigate":
        path = normalize_navigation_path(str(arguments.get("path") or ""), permissions)
        if path is None:
            pages = "、".join(f"{item['label']} {item['path']}" for item in page_directory(permissions))
            message = f"当前账号没有权限打开该页面。可用页面：{pages}" if pages else "当前账号没有权限打开管理页面"
            return _error(name, message)
        title = str(arguments.get("title") or "").strip()
        return {
            "kind": "navigate",
            "ok": True,
            "result": {"path": path, "title": title},
            "error": "",
            "summary": f"打开页面 {title or path}",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": None,
            "navigate": path,
        }

    if name == "api_call":
        api_id = str(arguments.get("api_id") or "").strip()
        operation = get_operation(app, api_id)
        if operation is None:
            return _error(name, f"未知接口 id：{api_id}。先用 api_search 搜索。")
        if not _allowed(operation, permissions):
            return _error(name, f"当前账号没有权限调用 {operation.id}")
        if not operation.supported:
            return _error(
                name,
                f"{operation.summary} 需要文件或表单上传，请在对应页面操作；可以用 ui_navigate 打开页面。",
            )
        path_params = arguments.get("path_params")
        query = arguments.get("query")
        body = arguments.get("body")
        attachment_id = str(arguments.get("attachment_id") or "").strip()
        if not attachment_id and isinstance(body, dict) and isinstance(body.get("attachment_id"), str):
            attachment_id = body["attachment_id"].strip()
        path_params = path_params if isinstance(path_params, dict) else {}
        query = query if isinstance(query, dict) else {}
        missing_path = _path_missing(operation, path_params)
        if missing_path:
            return _error(name, f"缺少路径参数：{', '.join(missing_path)}")
        missing_query = _missing_required(operation, query)
        if missing_query:
            return _error(name, f"缺少必填查询参数：{', '.join(missing_query)}")
        if operation.multipart_field:
            if not attachment_id:
                return _error(name, "该上传接口需要 attachment_id，请先让用户在聊天框上传文件，或用 ui_navigate 打开页面。")
            body = {**(body if isinstance(body, dict) else {}), "attachment_id": attachment_id}
        else:
            if operation.body_required and body is None:
                return _error(name, "该接口需要 JSON 请求体，请先用 api_describe 查看 body_example")
            if body is not None and not isinstance(body, dict | list):
                return _error(name, "body 必须是 JSON 对象或数组")
        reason = str(arguments.get("reason") or "").strip() or operation.summary

        if operation.read_only or auto_mode:
            multipart_file = None
            if operation.multipart_field:
                try:
                    multipart_file = load_multipart_attachment(
                        admin_id=admin_id, operation=operation, body=body
                    )
                except ValueError as err:
                    return _error(name, str(err))
            outcome = await execute_api(
                app,
                token,
                operation,
                path_params=path_params,
                query=query,
                body=body,
                multipart_file=multipart_file,
                timeout_seconds=120.0 if not operation.read_only else 60.0,
            )
            data = rewrite_public_links(outcome.get("data"), public_origin)
            return {
                "kind": "result",
                "ok": bool(outcome.get("ok")),
                "result": compact_result(data) if outcome.get("ok") else None,
                "raw_result": data if outcome.get("ok") else None,
                "invalidate": []
                if operation.read_only or not outcome.get("ok")
                else invalidate_keys_for_path(operation.path),
                "error": str(outcome.get("error") or ""),
                "summary": _summary_from_result(operation, outcome),
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "approval": None,
                "navigate": None,
                "status": outcome.get("status"),
            }

        preview = preview_request(operation, path_params, query, body)
        try:
            approval = _create_approval_sync(
                conversation_id=conversation_id,
                admin_id=admin_id,
                tool_call_id=tool_call_id,
                operation=operation,
                path_params=path_params,
                query=query,
                body=body,
                reason=reason,
            )
        except Exception as error:  # noqa: BLE001
            return _error(name, f"创建审批失败：{error}")
        approval["preview"] = preview
        return {
            "kind": "approval",
            "ok": True,
            "result": None,
            "error": "",
            "summary": f"等待确认：{operation.method} {preview['path']}",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "approval": approval,
            "navigate": None,
        }

    return _error(name, f"未知工具：{name}")


def load_multipart_attachment(
    *, admin_id: int, operation: ApiOperation, body: Any
) -> tuple[str, str, str, bytes] | None:
    if not operation.multipart_field or not isinstance(body, dict):
        return None
    att_id = str(body.get("attachment_id") or "").strip()
    if not att_id:
        return None
    session = get_session_factory()()
    try:
        filename, content_type, raw = read_attachment_bytes(
            session, admin_id=admin_id, attachment_id=att_id, max_bytes=100 * 1024 * 1024
        )
        return operation.multipart_field, filename, content_type, raw
    finally:
        session.close()


def approval_preview(row) -> dict[str, Any]:
    payload = approval_payload(row)
    data = payload.get("body")
    return {
        "method": payload["method"],
        "path": payload["path"],
        "query": redact_value(payload.get("query") or {}),
        "body": redact_value(data) if data is not None else None,
    }
