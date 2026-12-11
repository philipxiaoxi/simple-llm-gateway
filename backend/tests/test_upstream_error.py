from __future__ import annotations

import httpx

from app.services.upstream_error import (
    MAX_DETAIL_CHARS,
    describe_response_error,
    describe_upstream_error,
    dump_error_detail,
    shrink,
)


def test_describe_upstream_error_collects_request_and_response() -> None:
    request = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    response = httpx.Response(
        502,
        headers={"x-request-id": "req-1", "set-cookie": "secret=1"},
        text="upstream exploded",
        request=request,
    )
    error = httpx.HTTPStatusError("502 Bad Gateway", request=request, response=response)

    detail = describe_upstream_error(error)
    assert detail["type"] == "HTTPStatusError"
    assert detail["method"] == "POST"
    assert detail["endpoint"] == "https://api.example.com/v1/chat/completions"
    assert detail["upstream_status"] == 502
    assert detail["response_headers"] == {"x-request-id": "req-1"}
    assert detail["response_body"] == "upstream exploded"
    assert "set-cookie" not in detail["response_headers"]


def test_describe_response_error_keeps_http_status_and_error_fields() -> None:
    detail = describe_response_error(
        400,
        {"error": {"type": "invalid_request_error", "status": "FAILED", "message": "bad request"}},
        endpoint="https://api.anthropic.com/v1/messages",
    )
    # HTTP 状态不被上游 error.status 覆盖
    assert detail["upstream_status"] == 400
    assert detail["upstream_status_text"] == "FAILED"
    assert detail["upstream_type"] == "invalid_request_error"
    assert detail["upstream_message"] == "bad request"
    assert detail["endpoint"] == "https://api.anthropic.com/v1/messages"


def test_dump_error_detail_truncates_oversized_body() -> None:
    detail = shrink({"upstream_status": 500, "response_body": "x" * 20_000})
    text = dump_error_detail(detail)
    assert text is not None
    assert len(text) <= MAX_DETAIL_CHARS
    assert detail["response_body_truncated"] is True
