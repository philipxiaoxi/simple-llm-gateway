from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
from anyio import CancelScope
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.config import get_settings
from app.db import get_session_factory
from app.errors import protocol_error
from app.models import ApiKey, RequestLog, UpstreamAccount
from app.providers import get_provider
from app.services.bridge import (
    AnthropicStreamTranslator,
    ResponsesStreamCollector,
    ResponsesStreamTranslator,
    _dump_model,
    _passthrough_keys,
    anthropic_extra_to_openai,
    anthropic_to_openai_messages,
    call_chat,
    call_responses,
    chat_completion_to_responses,
    count_openai_tokens,
    ensure_stream_usage,
    estimate_usage,
    extract_reasoning_from_openai_chunk,
    extract_text_from_openai_chunk,
    extract_usage,
    input_to_messages,
    messages_need_reasoning_replay,
    openai_response_to_anthropic,
    pick_usage_from_chunk,
    prepare_credential,
    promote_reasoning_to_content,
    reasoning_map_from_responses_payload,
    responses_event_to_dict,
    responses_extra_passthrough,
    responses_extra_to_chat,
    responses_payload_to_dict,
    responses_sse,
    sanitize_responses_input,
    sse_event,
    stream_openai_chunks,
)
from app.services.client_meta import client_meta, lookup_ip_location
from app.services.conversation import (
    conversation_fingerprint,
    extract_session_key,
    find_continuation_log,
)
from app.services.credentials import CredentialError
from app.services.header_spoof import spoof_identity
from app.services.key_models import ModelResolution, build_model_catalog
from app.services.log_content import enqueue_content, remember_replay, replay_for_calls
from app.services.model_caps import serialize_record
from app.services.reasoning import (
    inject_reasoning_into_messages,
    merge_reasoning_maps,
    reasoning_map_from_anthropic_content,
    reasoning_map_from_anthropic_messages,
    reasoning_map_from_messages,
    reasoning_map_from_openai_payload,
    tool_call_ids_from_message,
)
from app.services.upstream_error import (
    describe_response_error,
    describe_upstream_error,
    dump_error_detail,
)

# 列表页错误摘要的长度上限；完整现场放在 error_detail
MAX_ERROR_MESSAGE_CHARS = 1000


def elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _clip_error_text(text: str | None) -> str | None:
    if not text:
        return None
    text = text.strip()
    if not text:
        return None
    if len(text) <= MAX_ERROR_MESSAGE_CHARS:
        return text
    return f"{text[:MAX_ERROR_MESSAGE_CHARS]}…（共 {len(text)} 字符，详情见下方错误详情）"


def billed_total(prompt: int | None, completion: int | None, total: int | None) -> int | None:
    if total is not None:
        return total
    if prompt is not None or completion is not None:
        return (prompt or 0) + (completion or 0)
    return None


def accumulate_usage(
    stored: tuple[int | None, int | None, int | None],
    incoming: tuple[int | None, int | None, int | None],
) -> tuple[int | None, int | None, int | None]:
    stored_prompt, stored_completion, stored_total = stored
    prompt, completion, total = incoming
    billed = billed_total(prompt, completion, total)
    next_prompt = stored_prompt if prompt is None else (stored_prompt or 0) + prompt
    next_completion = stored_completion if completion is None else (stored_completion or 0) + completion
    if billed is not None:
        next_total = (stored_total or 0) + billed
    elif next_prompt is not None or next_completion is not None:
        next_total = (next_prompt or 0) + (next_completion or 0)
    else:
        next_total = stored_total
    return next_prompt, next_completion, next_total


def _finalize_request_log(
    *,
    account_id: int,
    api_key_id: int,
    protocol: str,
    model: str,
    stream: bool,
    status: str,
    http_status: int,
    error_text: str | None,
    usage: tuple[int | None, int | None, int | None],
    started: float,
    request_body: Any,
    response_body: Any,
    request_headers: dict[str, str] | None,
    reasoning_map: dict[str, str] | None = None,
    model_resolution: ModelResolution | None = None,
    ip_location: str | None = None,
    peer: str | None = None,
    error_detail: dict[str, Any] | None = None,
) -> None:
    session = get_session_factory()()
    try:
        log = save_log(
            session,
            account_id=account_id,
            api_key_id=api_key_id,
            protocol=protocol,
            model=model,
            stream=stream,
            status=status,
            http_status=http_status,
            # 列表页展示的可读摘要；结构化现场放在 error_detail，供详情页排查
            error_message=_clip_error_text(error_text),
            error_detail=error_detail,
            usage=usage,
            latency_ms=elapsed_ms(started),
            request_body=request_body,
            response_body=response_body,
            request_headers=request_headers,
            reasoning_map=reasoning_map,
            model_resolution=model_resolution,
            ip_location=ip_location,
            peer=peer,
        )
        stored_key = session.get(ApiKey, api_key_id)
        capture = get_settings().request_content_capture_enabled and stored_key is not None and stored_key.log_content_enabled
        if stored_key is not None:
            # last_used_at 按分钟节流：高频请求下避免每请求都 UPDATE 一行、放大 SQLite 写锁
            now = utcnow()
            last_used = stored_key.last_used_at
            if last_used is None or (now - last_used).total_seconds() >= 60:
                stored_key.last_used_at = now
        log_id, session_key = log.id, log.session_key
        session.commit()
    finally:
        session.close()
    remember_replay(api_key_id, account_id, session_key, reasoning_map)
    if capture:
        enqueue_content(log_id, protocol, request_body, response_body, request_headers, reasoning_map)


async def _finalize_request_log_async(
    *,
    account_id: int,
    api_key_id: int,
    protocol: str,
    model: str,
    stream: bool,
    status: str,
    http_status: int,
    error_text: str | None,
    usage: tuple[int | None, int | None, int | None],
    started: float,
    request_body: Any,
    response_body: Any,
    request_headers: dict[str, str] | None,
    reasoning_map: dict[str, str] | None = None,
    model_resolution: ModelResolution | None = None,
    peer: str | None = None,
    error_detail: dict[str, Any] | None = None,
) -> None:
    # Starlette cancels the streaming scope when the peer disconnects.
    with CancelScope(shield=True):
        ip = client_meta(request_headers, peer=peer).get("client_ip")
        location = await lookup_ip_location(ip)
        await asyncio.to_thread(
            _finalize_request_log,
            account_id=account_id,
            api_key_id=api_key_id,
            protocol=protocol,
            model=model,
            stream=stream,
            status=status,
            http_status=http_status,
            error_text=error_text,
            error_detail=error_detail,
            usage=usage,
            started=started,
            request_body=request_body,
            response_body=response_body,
            request_headers=request_headers,
            reasoning_map=reasoning_map,
            model_resolution=model_resolution,
            ip_location=location,
            peer=peer,
        )


def _output_text_from_openai(payload: dict[str, Any]) -> str:
    choice = (payload.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif content is None:
        text = ""
    else:
        text = json.dumps(content, ensure_ascii=False)
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        text = f"{reasoning}\n{text}" if text else reasoning
    return text


def _stream_output_text(protocol: str, collector: Any, translator: Any) -> str:
    if protocol == "anthropic_messages":
        parts: list[str] = []
        if translator.reasoning:
            parts.append(translator.reasoning)
        if translator.text:
            parts.append(translator.text)
        for tool in translator.tools:
            parts.append(str(tool.get("arguments") or ""))
        return "\n".join(parts)
    return f"{collector.reasoning}{collector.text}"


def reconstruct_anthropic_from_sse(sse_text: str, model: str) -> dict[str, Any]:
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    tool_blocks: list[dict[str, Any]] = []
    usage: dict[str, Any] = {}
    stop_reason = "end_turn"
    message_id = None
    current_tool: dict[str, Any] | None = None
    for match in re.finditer(r"data:\s*(\{.*\})", sse_text):
        try:
            event = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        event_type = event.get("type")
        if event_type == "message_start":
            message_id = (event.get("message") or {}).get("id")
        elif event_type == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                current_tool = {
                    "type": "tool_use",
                    "id": block.get("id"),
                    "name": block.get("name"),
                    "input": block.get("input") or {},
                    "_json": "",
                }
        elif event_type == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "thinking_delta":
                thinking_parts.append(delta.get("thinking") or "")
            elif delta.get("type") == "text_delta":
                text_parts.append(delta.get("text") or "")
            elif delta.get("type") == "input_json_delta" and current_tool is not None:
                current_tool["_json"] = str(current_tool.get("_json") or "") + (delta.get("partial_json") or "")
        elif event_type == "content_block_stop" and current_tool is not None:
            raw_json = current_tool.pop("_json", "")
            if raw_json:
                try:
                    current_tool["input"] = json.loads(raw_json)
                except json.JSONDecodeError:
                    current_tool["input"] = {"raw": raw_json}
            tool_blocks.append(current_tool)
            current_tool = None
        elif event_type == "message_delta":
            delta = event.get("delta") or {}
            if delta.get("stop_reason"):
                stop_reason = delta["stop_reason"]
            if event.get("usage"):
                usage = event["usage"]
    content: list[dict[str, Any]] = []
    thinking = "".join(thinking_parts)
    if thinking:
        content.append({"type": "thinking", "thinking": thinking})
    text = "".join(text_parts)
    if text:
        content.append({"type": "text", "text": text})
    content.extend(tool_blocks)
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "content": content,
        "model": model,
        "stop_reason": stop_reason,
        "usage": {
            "input_tokens": usage.get("input_tokens") or 0,
            "output_tokens": usage.get("output_tokens") or 0,
        },
    }


def parse_json(value: str | None) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def save_log(
    db: Session,
    *,
    account_id: int,
    api_key_id: int,
    protocol: str,
    model: str | None,
    stream: bool,
    status: str,
    http_status: int,
    error_message: str | None,
    usage: tuple[int | None, int | None, int | None],
    latency_ms: int,
    request_body: Any,
    response_body: Any,
    request_headers: dict[str, str] | None = None,
    reasoning_map: dict[str, str] | None = None,
    model_resolution: ModelResolution | None = None,
    ip_location: str | None = None,
    peer: str | None = None,
    error_detail: dict[str, Any] | None = None,
) -> RequestLog:
    prompt, completion, total = usage
    error_detail_json = dump_error_detail(error_detail)
    now = utcnow()
    session_key = extract_session_key(request_body if isinstance(request_body, dict) else None, request_headers)
    meta = client_meta(request_headers, peer=peer)
    stored_key = db.get(ApiKey, api_key_id)
    existing = find_continuation_log(
        db,
        account_id=account_id,
        api_key_id=api_key_id,
        protocol=protocol,
        session_key=session_key,
    )
    if existing is not None:
        existing.model = model
        if model_resolution is not None:
            existing.requested_model = model_resolution.requested
            existing.model_alias = model_resolution.alias
            existing.model_public_id = model_resolution.public_id
        existing.stream = stream
        existing.status = status
        existing.http_status = http_status
        existing.error_message = error_message
        existing.error_detail = error_detail_json
        existing.prompt_tokens, existing.completion_tokens, existing.total_tokens = accumulate_usage(
            (existing.prompt_tokens, existing.completion_tokens, existing.total_tokens),
            (prompt, completion, total),
        )
        existing.latency_ms = (existing.latency_ms or 0) + latency_ms
        # 单次调用耗时单独留痕：合并行的 latency_ms 是会话累计，不能进延迟监控口径
        existing.last_latency_ms = latency_ms
        existing.turn_count = (existing.turn_count or 1) + 1
        existing.updated_at = now
        if session_key:
            existing.session_key = session_key
        _apply_client_meta(existing, meta)
        db.flush()
        return existing
    stored_account = db.get(UpstreamAccount, account_id)
    log = RequestLog(
        account_id=account_id,
        account_name=stored_account.name if stored_account is not None else None,
        account_source=stored_account.source if stored_account is not None else "upstream",
        api_key_id=api_key_id,
        api_key_name=stored_key.name if stored_key is not None else None,
        protocol=protocol,
        model=model,
        requested_model=model_resolution.requested if model_resolution is not None else None,
        model_alias=model_resolution.alias if model_resolution is not None else None,
        model_public_id=model_resolution.public_id if model_resolution is not None else None,
        stream=stream,
        status=status,
        http_status=http_status,
        error_message=error_message,
        error_detail=error_detail_json,
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=billed_total(prompt, completion, total),
        latency_ms=latency_ms,
        last_latency_ms=latency_ms,
        turn_count=1,
        created_at=now,
        updated_at=now,
        session_key=session_key,
        client_ip=meta["client_ip"],
        user_agent=meta["user_agent"],
        client_name=meta["client_name"],
        ip_location=ip_location,
    )
    db.add(log)
    db.flush()
    return log


def _apply_client_meta(log: RequestLog, meta: dict[str, str | None]) -> None:
    if meta["client_ip"]:
        log.client_ip = meta["client_ip"]
    if meta["user_agent"]:
        log.user_agent = meta["user_agent"]
    if meta["client_name"]:
        log.client_name = meta["client_name"]


def _spoof_identity(
    body: Any,
    request_headers: dict[str, str] | None,
    api_key_id: int | None,
    account_id: int,
):
    """本次请求的伪装身份：客户端会话标识优先，缺失时用 api key + 账号 + 对话指纹兜底。"""
    payload = body if isinstance(body, dict) else None
    session_key = extract_session_key(payload, request_headers)
    seed = f"{api_key_id}:{account_id}:{conversation_fingerprint(payload) or ''}"
    return spoof_identity(session_key, seed)


async def handle_chat(
    db: Session,
    api_key: ApiKey,
    account: UpstreamAccount,
    body: dict[str, Any],
    protocol: str,
    request_headers: dict[str, str] | None = None,
    model_resolution: ModelResolution | None = None,
    peer: str | None = None,
) -> JSONResponse | StreamingResponse:
    started = time.perf_counter()
    stream = body.get("stream") is True
    model = str(body.get("model") or "")
    try:
        credential = await prepare_credential(account, db)
        db.commit()
    except (CredentialError, ValueError) as error:
        status_code = getattr(error, "status_code", 403)
        await _finalize_request_log_async(
            account_id=account.id,
            api_key_id=api_key.id,
            protocol=protocol,
            model=model,
            stream=stream,
            status="error",
            http_status=status_code,
            error_text=str(error),
            usage=(None, None, None),
            started=started,
            request_body=body,
            response_body=None,
            peer=peer,
            request_headers=request_headers,
            model_resolution=model_resolution,
        )
        return protocol_error(protocol, status_code, str(error))

    provider = get_provider(account.provider)
    if provider.can_passthrough(protocol):
        return await handle_anthropic_passthrough(
            db,
            api_key,
            account,
            body,
            credential,
            started,
            request_headers,
            model_resolution=model_resolution,
            peer=peer,
        )

    if protocol == "anthropic_messages":
        messages = anthropic_to_openai_messages(body)
        extra = anthropic_extra_to_openai(body)
    elif protocol == "openai_responses":
        messages = input_to_messages(body)
        extra = responses_extra_passthrough(body)
    else:
        messages = [dict(item) if isinstance(item, dict) else item for item in (body.get("messages") or [])]
        extra = _passthrough_keys(body)

    extra.pop("stream", None)
    extra.pop("thinking", None)
    if stream and protocol != "openai_responses":
        extra = ensure_stream_usage(extra)
    session_key = extract_session_key(body, request_headers)
    inbound_reasoning = reasoning_map_from_messages(messages)
    stored_reasoning = merge_reasoning_maps(
        replay_for_calls(api_key.id, account.id, session_key, (
            call_id for message in messages if isinstance(message, dict) and message.get("role") == "assistant"
            for call_id in tool_call_ids_from_message(message)
        )),
        inbound_reasoning,
    )
    account_snapshot = {
        "id": account.id,
        "name": account.name,
        "provider": account.provider,
        "base_url": account.base_url,
        "source": account.source,
        "auth_type": account.auth_type,
        "api_key_encrypted": account.api_key_encrypted,
        "header_spoof": account.header_spoof or "none",
        "agent_route_id": account.agent_route_id,
        "status": account.status,
    }
    api_key_id = api_key.id
    db.commit()
    db.close()
    account = SimpleNamespace(**account_snapshot)
    api_key = SimpleNamespace(id=api_key_id)
    inject_reasoning_into_messages(messages, stored_reasoning)

    # Responses 请求里若历史带工具调用，需要在 assistant 消息上回传 reasoning_content；
    # 而 Responses 协议直透会把注入旁路掉，所以这类请求改走 Chat Completions 上游后再转回
    # Responses 结构（其余 Responses 请求继续走 litellm 的 Responses 桥接）。
    responses_via_chat = protocol == "openai_responses" and (
        messages_need_reasoning_replay(messages) or get_provider(account.provider).responses_via_chat
    )
    if responses_via_chat:
        extra = responses_extra_to_chat(body)
        if stream:
            extra = ensure_stream_usage(extra)

    if stream:
        with _spoof_identity(body, request_headers, api_key.id, account.id):
            return await _stream_response(
                db,
                api_key,
                account,
                body,
                protocol,
                model,
                messages,
                extra,
                credential,
                started,
                request_headers,
                inbound_reasoning,
                responses_input=sanitize_responses_input(body.get("input")),
                responses_via_chat=responses_via_chat,
                peer=peer,
                model_resolution=model_resolution,
            )

    try:
        with _spoof_identity(body, request_headers, api_key.id, account.id):
            if protocol == "openai_responses" and not responses_via_chat:
                result = await call_responses(
                    account, sanitize_responses_input(body.get("input")), model, False, extra, credential
                )
            else:
                result = await call_chat(account, messages, model, False, extra, credential)
    except Exception as error:
        return await _fail(
            api_key,
            account,
            body,
            protocol,
            model,
            stream,
            started,
            error,
            request_headers,
            model_resolution=model_resolution,
            peer=peer,
        )
    openai_payload = _dump_model(result)

    if protocol == "anthropic_messages":
        payload = openai_response_to_anthropic(openai_payload, model)
    elif protocol == "openai_responses":
        payload = (
            chat_completion_to_responses(openai_payload, model)
            if responses_via_chat
            else responses_payload_to_dict(result)
        )
    else:
        payload = promote_reasoning_to_content(openai_payload)

    usage = extract_usage(openai_payload)
    if usage[0] is None and usage[1] is None and usage[2] is None:
        usage = await estimate_usage(model, messages, _output_text_from_openai(openai_payload))
    if protocol == "openai_responses" and not responses_via_chat:
        reasoning_map = reasoning_map_from_responses_payload(payload)
    else:
        reasoning_map = reasoning_map_from_openai_payload(openai_payload)
    await _finalize_request_log_async(
        account_id=account.id,
        api_key_id=api_key.id,
        protocol=protocol,
        model=model,
        stream=False,
        status="success",
        http_status=200,
        error_text=None,
        usage=usage,
        started=started,
        request_body=body,
        response_body=payload,
        request_headers=request_headers,
        reasoning_map=merge_reasoning_maps(inbound_reasoning, reasoning_map),
        model_resolution=model_resolution,
        peer=peer,
    )
    return JSONResponse(payload)


async def _stream_response(
    db: Session,
    api_key: ApiKey,
    account: UpstreamAccount,
    body: dict[str, Any],
    protocol: str,
    model: str,
    messages: list[dict[str, Any]],
    extra: dict[str, Any],
    credential: str,
    started: float,
    request_headers: dict[str, str] | None = None,
    inbound_reasoning: dict[str, str] | None = None,
    responses_input: Any = None,
    responses_via_chat: bool = False,
    model_resolution: ModelResolution | None = None,
    peer: str | None = None,
) -> StreamingResponse | JSONResponse:
    try:
        if protocol == "openai_responses" and not responses_via_chat:
            result = await call_responses(account, responses_input, model, True, extra, credential)
        else:
            result = await call_chat(account, messages, model, True, extra, credential)
    except Exception as error:
        return await _fail(
            api_key,
            account,
            body,
            protocol,
            model,
            True,
            started,
            error,
            request_headers,
            model_resolution=model_resolution,
            peer=peer,
        )

    message_id = f"msg_{uuid.uuid4().hex}"
    account_id = account.id
    api_key_id = api_key.id

    async def event_source() -> AsyncIterator[bytes]:
        collector = OpenAIStreamCollector()
        responses_collector = (
            ResponsesStreamCollector(f"resp_{uuid.uuid4().hex}", model)
            if protocol == "openai_responses" and not responses_via_chat
            else None
        )
        responses_translator = (
            ResponsesStreamTranslator(f"resp_{uuid.uuid4().hex}", model)
            if responses_via_chat
            else None
        )
        translator = AnthropicStreamTranslator(message_id, model)
        usage = (None, None, None)
        error_text: str | None = None
        error_detail: dict[str, Any] | None = None
        status = "success"
        http_status = 200
        response_body: Any = None
        response_map: dict[str, str] = {}
        terminal_events: list[bytes] = []
        try:
            if protocol == "anthropic_messages":
                for event in translator.start():
                    yield event
            if protocol == "openai_responses" and responses_collector is not None:
                # litellm 流自带 response.created 等官方事件，直接透传
                async for event in result:
                    data = responses_event_to_dict(event)
                    responses_collector.feed(data)
                    encoded = responses_sse(data)
                    if data.get("type") in {"response.completed", "response.incomplete", "response.failed"}:
                        terminal_events.append(encoded)
                    else:
                        yield encoded
            else:
                async for chunk in stream_openai_chunks(result):
                    usage_candidate = pick_usage_from_chunk(chunk)
                    if usage_candidate is not None:
                        usage = usage_candidate
                    if responses_translator is not None:
                        for event in responses_translator.feed(chunk):
                            yield event
                        continue
                    if protocol == "anthropic_messages":
                        for event in translator.feed(chunk):
                            yield event
                    else:
                        collector.feed(chunk)
                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
            if protocol == "anthropic_messages":
                terminal_events.extend(translator.finish())
                response_body = translator.payload()
                response_map = translator.reasoning_map()
                usage = translator.usage
            elif responses_translator is not None:
                terminal_events.extend(responses_translator.finish())
                response_body = responses_translator.payload()
                response_map = responses_translator.reasoning_map()
                usage = responses_translator.usage
            elif responses_collector is not None:
                response_body = responses_collector.payload()
                response_map = responses_collector.reasoning_map()
                usage = responses_collector.usage
            else:
                terminal_events.append(b"data: [DONE]\n\n")
                response_body = {"choices": [{"message": collector.message()}]}
                response_map = collector.reasoning_map()
            if usage[0] is None and usage[1] is None and usage[2] is None:
                if responses_translator is not None:
                    usage = await estimate_usage(model, messages, responses_translator.text)
                elif responses_collector is not None:
                    usage = await estimate_usage(model, messages, responses_collector.text)
                else:
                    usage = await estimate_usage(model, messages, _stream_output_text(protocol, collector, translator))
        except Exception as error:
            terminal_events.clear()
            status = "error"
            http_status, error_text = classify_upstream_error(error)
            error_detail = describe_upstream_error(error)
            if protocol == "anthropic_messages":
                yield sse_event(
                    "error",
                    {"type": "error", "error": {"type": "api_error", "message": error_text}},
                )
            elif responses_translator is not None or responses_collector is not None:
                response_id = (
                    responses_translator.response_id
                    if responses_translator is not None
                    else responses_collector.response_id
                )
                yield responses_sse(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "failed",
                            "error": {"code": "server_error", "message": error_text},
                            "model": model,
                        },
                    }
                )
            else:
                yield f"data: {json.dumps({'error': {'message': error_text}}, ensure_ascii=False)}\n\n".encode()
        finally:
            await _finalize_request_log_async(
                account_id=account_id,
                api_key_id=api_key_id,
                protocol=protocol,
                model=model,
                stream=True,
                status=status,
                http_status=http_status,
                error_text=error_text,
                error_detail=error_detail,
                usage=usage,
                started=started,
                request_body=body,
                response_body=response_body,
                request_headers=request_headers,
                reasoning_map=merge_reasoning_maps(inbound_reasoning or {}, response_map),
                model_resolution=model_resolution,
                peer=peer,
            )
        for event in terminal_events:
            yield event

    return StreamingResponse(event_source(), media_type="text/event-stream")


class OpenAIStreamCollector:
    def __init__(self) -> None:
        self.text = ""
        self.reasoning = ""
        self.tools: dict[int, dict[str, Any]] = {}

    def feed(self, chunk: dict[str, Any]) -> None:
        self.text += extract_text_from_openai_chunk(chunk)
        self.reasoning += extract_reasoning_from_openai_chunk(chunk)
        choices = chunk.get("choices") or []
        if not choices:
            return
        delta = (choices[0] or {}).get("delta") or {}
        for tool in delta.get("tool_calls") or []:
            if not isinstance(tool, dict):
                continue
            index = int(tool.get("index") or 0)
            record = self.tools.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            if tool.get("id"):
                record["id"] = tool["id"]
            function = tool.get("function") or {}
            if function.get("name"):
                record["function"]["name"] = function["name"]
            if function.get("arguments"):
                record["function"]["arguments"] += function["arguments"]

    def message(self) -> dict[str, Any]:
        text = self.text
        if not text.strip() and self.reasoning and not self.tools:
            text = self.reasoning
        payload: dict[str, Any] = {"role": "assistant", "content": text}
        if self.reasoning and self.tools:
            payload["reasoning_content"] = self.reasoning
        if self.tools:
            payload["tool_calls"] = [self.tools[index] for index in sorted(self.tools)]
        return payload

    def reasoning_map(self) -> dict[str, str]:
        if not self.reasoning:
            return {}
        return {str(tool["id"]): self.reasoning for tool in self.tools.values() if tool.get("id")}


def classify_upstream_error(error: Exception) -> tuple[int, str]:
    """按上游语义归类错误：请求级 4xx 透传，超时 504，其余 502。

    上游返回 invalid_request_error / BadRequestError、限流、找不到模型之类属于客户端可
    处理的问题，一律记成 502 会误导告警、重试策略与排查；401/403 是网关侧账号/凭据问题，
    对客户端仍按 502 返回，避免被误解为自己的鉴权失败。
    """
    upstream_status = getattr(error, "status_code", None)
    if not isinstance(upstream_status, int):
        upstream_status = getattr(getattr(error, "response", None), "status_code", None)
    message = str(error)
    code = getattr(error, "code", None)
    if isinstance(code, str) and code and code not in message:
        message = f"{message} (code: {code})"
    if isinstance(upstream_status, int) and 400 <= upstream_status < 500 and upstream_status not in (401, 403):
        return upstream_status, message
    if "timeout" in message.lower():
        return 504, message
    return 502, message


async def _fail(
    api_key: ApiKey,
    account: UpstreamAccount,
    body: dict[str, Any],
    protocol: str,
    model: str,
    stream: bool,
    started: float,
    error: Exception,
    request_headers: dict[str, str] | None = None,
    model_resolution: ModelResolution | None = None,
    peer: str | None = None,
) -> JSONResponse:
    status_code, message = classify_upstream_error(error)
    await _finalize_request_log_async(
        account_id=account.id,
        api_key_id=api_key.id,
        protocol=protocol,
        model=model,
        stream=stream,
        status="error",
        http_status=status_code,
        error_text=message,
        error_detail=describe_upstream_error(error),
        usage=(None, None, None),
        started=started,
        request_body=body,
        response_body=None,
        request_headers=request_headers,
        model_resolution=model_resolution,
        peer=peer,
    )
    return protocol_error(protocol, status_code, message)


async def handle_anthropic_passthrough(
    db: Session,
    api_key: ApiKey,
    account: UpstreamAccount,
    body: dict[str, Any],
    credential: str,
    started: float,
    request_headers: dict[str, str] | None = None,
    model_resolution: ModelResolution | None = None,
    peer: str | None = None,
) -> JSONResponse | StreamingResponse:
    stream = body.get("stream") is True
    model = str(body.get("model") or "")
    inbound_reasoning = reasoning_map_from_anthropic_messages(body.get("messages") if isinstance(body, dict) else None)
    if stream:
        with _spoof_identity(body, request_headers, api_key.id, account.id):
            return _stream_anthropic_passthrough(
                api_key,
                account,
                body,
                credential,
                started,
                request_headers,
                inbound_reasoning,
                model_resolution=model_resolution,
                peer=peer,
            )
    try:
        with _spoof_identity(body, request_headers, api_key.id, account.id):
            status_code, payload = await get_provider(account.provider).post_native(
                account, body, credential, request_headers
            )
    except Exception as error:
        return await _fail(
            api_key,
            account,
            body,
            "anthropic_messages",
            model,
            False,
            started,
            error,
            request_headers,
            model_resolution=model_resolution,
            peer=peer,
        )

    usage = extract_usage(payload if isinstance(payload, dict) else {})
    ok = status_code < 400
    await _finalize_request_log_async(
        account_id=account.id,
        api_key_id=api_key.id,
        protocol="anthropic_messages",
        model=model,
        stream=False,
        status="success" if ok else "error",
        http_status=status_code,
        error_text=None if ok else _anthropic_error_message(payload),
        error_detail=None if ok else describe_response_error(status_code, payload),
        usage=usage,
        started=started,
        request_body=body,
        response_body=payload,
        request_headers=request_headers,
        reasoning_map=merge_reasoning_maps(
            inbound_reasoning,
            reasoning_map_from_anthropic_content(payload.get("content") if isinstance(payload, dict) else None),
        ),
        model_resolution=model_resolution,
        peer=peer,
    )
    return JSONResponse(payload, status_code=status_code)


def _anthropic_error_message(payload: Any) -> str:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if payload.get("message"):
            return str(payload["message"])
    return "上游 Anthropic 请求失败"


def _stream_anthropic_passthrough(
    api_key: ApiKey,
    account: UpstreamAccount,
    body: dict[str, Any],
    credential: str,
    started: float,
    request_headers: dict[str, str] | None,
    inbound_reasoning: dict[str, str],
    model_resolution: ModelResolution | None = None,
    peer: str | None = None,
) -> StreamingResponse:
    provider = get_provider(account.provider)
    url, headers = provider.native_request(account, credential, request_headers)
    timeout = get_settings().request_timeout_seconds
    account_id = account.id
    api_key_id = api_key.id
    model = str(body.get("model") or "")
    capture = get_settings().request_content_capture_enabled and api_key.log_content_enabled

    async def event_source() -> AsyncIterator[bytes]:
        collected = bytearray()
        line_buffer = bytearray()
        skip_line = False
        capture_overflow = False
        native_usage = {}
        status = "success"
        http_status = 200
        error_text: str | None = None
        error_detail: dict[str, Any] | None = None
        response_body: Any = None
        usage: tuple[int | None, int | None, int | None] = (None, None, None)
        try:
            async with (
                httpx.AsyncClient(timeout=timeout) as client,
                client.stream("POST", url, headers=headers, json=body) as response,
            ):
                    http_status = response.status_code
                    if response.status_code >= 400:
                        raw = await response.aread()
                        status = "error"
                        try:
                            payload = json.loads(raw)
                        except json.JSONDecodeError:
                            payload = {
                                "type": "error",
                                "error": {"type": "api_error", "message": raw.decode("utf-8", errors="replace")[:300]},
                            }
                        error_text = _anthropic_error_message(payload)
                        error_detail = describe_response_error(response.status_code, payload, endpoint=url)
                        response_body = payload
                        yield sse_event("error", payload if payload.get("type") == "error" else {"type": "error", "error": payload})
                    else:
                        async for chunk in response.aiter_bytes():
                            if capture and not capture_overflow:
                                if len(collected) + len(chunk) <= 256 * 1024:
                                    collected.extend(chunk)
                                else:
                                    capture_overflow = True
                                    collected.clear()
                            yield chunk
                            start = 0
                            while start < len(chunk):
                                end = chunk.find(b"\n", start)
                                stop = len(chunk) if end == -1 else end
                                if not skip_line and len(line_buffer) + stop - start <= 32 * 1024:
                                    line_buffer.extend(memoryview(chunk)[start:stop])
                                else:
                                    skip_line = True
                                if end == -1:
                                    break
                                if not skip_line and line_buffer.startswith(b"data:") and (
                                    b'"message_start"' in line_buffer or b'"message_delta"' in line_buffer
                                ):
                                    try:
                                        event = json.loads(line_buffer[5:].strip())
                                        event_type = event.get("type")
                                        if event_type == "message_start":
                                            native_usage.update((event.get("message") or {}).get("usage") or {})
                                        elif event_type == "message_delta":
                                            native_usage.update(event.get("usage") or {})
                                    except (ValueError, AttributeError, TypeError):
                                        pass
                                line_buffer.clear()
                                skip_line = False
                                start = end + 1
                        usage = extract_usage({"usage": native_usage})
                        if capture_overflow:
                            response_body = ...
                        elif collected:
                            response_body = bytes(collected)
        except Exception as error:
            status = "error"
            http_status = 504 if "timeout" in str(error).lower() else 502
            error_text = str(error)
            error_detail = describe_upstream_error(error)
            yield sse_event(
                "error",
                {"type": "error", "error": {"type": "api_error", "message": error_text}},
            )
        finally:
            await _finalize_request_log_async(
                account_id=account_id,
                api_key_id=api_key_id,
                protocol="anthropic_messages",
                model=model,
                stream=True,
                status=status,
                http_status=http_status,
                error_text=error_text,
                error_detail=error_detail,
                usage=usage,
                started=started,
                request_body=body,
                response_body=response_body,
                request_headers=request_headers,
                reasoning_map=merge_reasoning_maps(
                    inbound_reasoning,
                    reasoning_map_from_anthropic_content(
                        response_body.get("content") if isinstance(response_body, dict) else None
                    ),
                ),
                model_resolution=model_resolution,
                peer=peer,
            )

    return StreamingResponse(event_source(), media_type="text/event-stream")


async def handle_count_tokens(
    account: UpstreamAccount,
    body: dict[str, Any],
    request_headers: dict[str, str] | None = None,
) -> JSONResponse:
    provider = get_provider(account.provider)
    try:
        with _spoof_identity(body, request_headers, None, account.id):
            native = await provider.count_tokens_native(account, body, request_headers)
    except Exception as error:
        return protocol_error("anthropic_messages", 502, str(error))
    if native is not None:
        status_code, payload = native
        return JSONResponse(payload, status_code=status_code)
    messages = anthropic_to_openai_messages(body)
    model = str(body.get("model") or "claude")
    tokens = await count_openai_tokens(model, messages)
    return JSONResponse({"input_tokens": tokens})


def list_models_payload(api_key: ApiKey) -> dict[str, Any]:
    catalog = build_model_catalog(api_key)
    created = int(time.time())
    data: list[dict[str, Any]] = []
    for entry in catalog:
        item: dict[str, Any] = {
            "id": entry.public_id,
            "object": "model",
            "created": created,
            "owned_by": entry.account.provider,
        }
        if entry.record is not None:
            caps = serialize_record(entry.record)
            item.update(
                {
                    "context_window": caps["context_window"],
                    "max_output_tokens": caps["max_output_tokens"],
                    "reasoning": caps["reasoning"],
                    "reasoning_efforts": caps["reasoning_efforts"],
                    "modalities": caps["modalities"],
                }
            )
        data.append(item)
    known = {entry.public_id for entry in catalog}
    for alias_row in api_key.aliases or []:
        if alias_row.alias in known:
            continue
        data.append({"id": alias_row.alias, "object": "model", "created": created, "owned_by": "alias"})
    return {"object": "list", "data": data}
