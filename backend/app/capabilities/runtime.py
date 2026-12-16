from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.orm import Session

from app.capabilities.base import CallContext, CapabilityError, Provider
from app.capabilities.deepseek_media import MEDIA_CAPABILITIES
from app.capabilities.diagram.errors import DiagramError
from app.capabilities.docparse.errors import DocParseError
from app.capabilities.douyin.errors import DouyinError
from app.capabilities.reference.errors import ReferenceError
from app.capabilities.registry import get_provider, resolve_tool
from app.capabilities.site.errors import SiteError
from app.info.errors import InfoError
from app.models import McpKey
from app.services import external_mcp
from app.services.knowledge import KnowledgeError
from app.services.mcp_auth import allowed_capability_ids
from app.services.mcp_logs import record_mcp_call


def _normalize_error(error: Exception) -> CapabilityError:
    if isinstance(error, CapabilityError):
        return error
    if isinstance(error, DiagramError):
        return CapabilityError(
            error.message,
            status_code=error.status_code,
            error_type=error.error_type,
            diagnostics=error.diagnostics,
        )
    if isinstance(
        error,
        KnowledgeError | DocParseError | SiteError | DouyinError | InfoError | ReferenceError,
    ):
        return CapabilityError(error.message, status_code=error.status_code, error_type=error.error_type)
    return CapabilityError(str(error), status_code=500, error_type="internal_error")


async def invoke_capability(
    db: Session,
    *,
    mcp_key: McpKey,
    capability_id: str,
    operation: str,
    payload: dict[str, Any] | None = None,
    system: bool = False,
    prebound_inputs: list[dict[str, Any]] | None = None,
    call_id: str | None = None,
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    is_external = capability_id.startswith(external_mcp.PREFIX)
    redact_body = is_external or capability_id in MEDIA_CAPABILITIES or capability_id == "pexafy"
    ensure_provider = get_provider(capability_id)
    if not is_external and (ensure_provider is None or ensure_provider.spec.status != "enabled"):
        raise CapabilityError("能力不存在或已停用", status_code=404, error_type="not_found")
    if capability_id not in allowed_capability_ids(mcp_key):
        raise CapabilityError(f"MCP Key 未授权能力 {capability_id}", status_code=403, error_type="permission_error")

    started = time.perf_counter()
    body = payload or {}
    try:
        if is_external:
            if system:
                raise CapabilityError("外部工具未向内置助手开放", 403, "permission_error")
            # The authorization read transaction must not hold a connection while the worker runs.
            db.commit()
            result = await external_mcp.invoke(
                capability_id,
                operation,
                body,
                mcp_key_id=mcp_key.id,
                prebound_inputs=prebound_inputs,
                call_id=call_id,
                on_progress=on_progress,
            )
        else:
            assert ensure_provider is not None
            result = await ensure_provider.dispatch(operation, body, CallContext(db=db, mcp_key=mcp_key, system=system))
        normalized = result if isinstance(result, dict) else {"result": result}
        record_mcp_call(
            db,
            mcp_key=mcp_key,
            capability_id=capability_id,
            operation=operation,
            success=True,
            latency_ms=int((time.perf_counter() - started) * 1000),
            http_status=200,
            request_body=None if redact_body else body,
            response_body=None if redact_body else normalized,
        )
        return normalized
    except Exception as error:
        cap_error = _normalize_error(error)
        record_mcp_call(
            db,
            mcp_key=mcp_key,
            capability_id=capability_id,
            operation=operation,
            success=False,
            latency_ms=int((time.perf_counter() - started) * 1000),
            error_message=cap_error.message,
            error_type=cap_error.error_type,
            http_status=cap_error.status_code,
            request_body=None if redact_body else body,
        )
        raise cap_error from error


async def invoke_tool(
    db: Session,
    *,
    mcp_key: McpKey,
    tool_name: str,
    payload: dict[str, Any] | None = None,
    system: bool = False,
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    resolved = resolve_tool(tool_name) or external_mcp.split_tool(tool_name)
    if resolved is None:
        raise CapabilityError(f"未知工具: {tool_name}", status_code=404, error_type="not_found")
    capability_id, operation = resolved
    return await invoke_capability(
        db,
        mcp_key=mcp_key,
        capability_id=capability_id,
        operation=operation,
        payload=payload,
        system=system,
        on_progress=on_progress,
    )


def require_provider(capability_id: str) -> Provider:
    provider = get_provider(capability_id)
    if provider is None or provider.spec.status != "enabled":
        raise CapabilityError("能力不存在或已停用", status_code=404, error_type="not_found")
    return provider
