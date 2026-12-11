"""把上游异常整理成可入库、可排查的详情。

客户端只会收到一句错误信息，但排查真正要回答的是「打到了哪个端点、上游到底返回了什么」。
这里统一收口：HTTP 状态、google.rpc 状态码、原始报文、请求 ID、额度恢复时间、
重试过哪些地址，序列化后写入 `request_logs.error_detail`，在「记录审计」详情页展示。
"""

from __future__ import annotations

import json
from typing import Any

# 单字段与整条详情的上限，避免上游返回超大报文把 SQLite 行撑爆
MAX_FIELD_CHARS = 4000
MAX_DETAIL_CHARS = 8000

# 只保留有诊断价值的响应头，避免把 Set-Cookie 之类的敏感信息带进审计
_DIAGNOSTIC_HEADERS = (
    "x-request-id",
    "request-id",
    "x-goog-request-id",
    "x-goog-api-client",
    "retry-after",
    "x-ratelimit-limit-requests",
    "x-ratelimit-remaining-requests",
    "x-ratelimit-reset-requests",
    "cf-ray",
    "server",
    "date",
)


def describe_upstream_error(error: BaseException) -> dict[str, Any]:
    """从异常里尽量还原上游的原始错误现场。"""
    detail: dict[str, Any] = {
        "type": type(error).__name__,
        "message": _clip(str(error), MAX_FIELD_CHARS),
    }
    # 供应商在 raise 前采集好的结构化信息（端点、rpc 状态、重试记录等）优先合并
    provided = getattr(error, "detail", None)
    if isinstance(provided, dict):
        for key, value in provided.items():
            if value is None or value == "" or value == [] or value == {}:
                continue
            detail[key] = value
    response = getattr(error, "response", None)
    request = getattr(response, "request", None)
    if request is not None:
        method = getattr(request, "method", None)
        url = str(getattr(request, "url", "") or "")
        if method:
            detail.setdefault("method", method)
        if url:
            detail.setdefault("endpoint", url)
    status = getattr(error, "status_code", None)
    if not isinstance(status, int):
        status = getattr(response, "status_code", None)
    if isinstance(status, int):
        detail.setdefault("upstream_status", status)
    if response is not None:
        headers = pick_headers(getattr(response, "headers", None))
        if headers:
            detail.setdefault("response_headers", headers)
        body = response_body(response)
        if body:
            detail.setdefault("response_body", _clip(body, MAX_FIELD_CHARS))
    if not isinstance(status, int) and "timeout" in type(error).__name__.lower():
        detail.setdefault("timeout", True)
    return shrink(detail)


def describe_response_error(
    status_code: int,
    payload: Any,
    *,
    endpoint: str | None = None,
) -> dict[str, Any]:
    """上游返回 4xx/5xx 报文但没抛异常时（原生直通），用响应体补一份详情。"""
    detail: dict[str, Any] = {"upstream_status": status_code}
    if endpoint:
        detail["endpoint"] = endpoint
    if isinstance(payload, dict):
        error = payload.get("error")
        source = error if isinstance(error, dict) else payload
        for key, target in (
            ("type", "upstream_type"),
            ("code", "upstream_code"),
            # 不能叫 upstream_status：那个字段专指 HTTP 状态码
            ("status", "upstream_status_text"),
            ("message", "upstream_message"),
        ):
            value = source.get(key)
            if isinstance(value, str | int) and str(value).strip():
                detail[target] = str(value)[:1000]
        details = source.get("details")
        if details:
            detail["upstream_details"] = _clip(json.dumps(details, ensure_ascii=False), MAX_FIELD_CHARS // 2)
    if payload is not None:
        body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
        detail["response_body"] = _clip(body, MAX_FIELD_CHARS)
    return shrink(detail)


def pick_headers(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    picked: dict[str, str] = {}
    for name in _DIAGNOSTIC_HEADERS:
        try:
            value = headers.get(name)
        except Exception:  # noqa: BLE001 - 不同客户端实现的 headers 接口不完全一致
            continue
        if value:
            picked[name] = _clip(str(value), 500)
    return picked


def response_body(response: Any) -> str:
    try:
        text = response.text
    except Exception:  # noqa: BLE001 - 流式响应未读完时读取会抛错，忽略即可
        return ""
    return text if isinstance(text, str) else ""


def dump_error_detail(detail: dict[str, Any] | None) -> str | None:
    if not detail:
        return None
    return json.dumps(detail, ensure_ascii=False, default=str)


def shrink(detail: dict[str, Any]) -> dict[str, Any]:
    """超过上限时先截断原始报文，再丢弃，保留结构化字段。"""
    text = json.dumps(detail, ensure_ascii=False, default=str)
    if len(text) <= MAX_DETAIL_CHARS:
        return detail
    body = detail.get("response_body")
    if isinstance(body, str):
        overflow = len(text) - MAX_DETAIL_CHARS
        detail["response_body"] = _clip(body, max(200, len(body) - overflow - 100))
        detail["response_body_truncated"] = True
        text = json.dumps(detail, ensure_ascii=False, default=str)
    if len(text) > MAX_DETAIL_CHARS:
        detail.pop("response_body", None)
        detail["response_body_truncated"] = True
    return detail


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…（截断，共 {len(text)} 字符）"
