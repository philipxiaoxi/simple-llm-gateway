from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from sqlalchemy.exc import OperationalError

from app.assistant.attachments import (
    attachment_payload,
    bind_attachments_to_conversation,
    list_conversation_attachments,
)
from app.assistant.context import (
    AUTO_COMPACT_THRESHOLD,
    compact_conversation_history,
    context_stats_payload,
    enforce_in_round_budget,
    estimate_messages_tokens,
    model_context_window,
)
from app.assistant.prompts import build_system_prompt
from app.assistant.sandbox import sandbox_manager
from app.assistant.skills_bridge import parse_enabled_skills, resolve_disclosed_skills
from app.assistant.store import (
    LEGACY_SYSTEM_PROMPTS,
    append_message,
    conversation_title_from_text,
    effective_execution_mode,
    get_conversation,
    load_llm_messages,
    settings_row,
    touch_conversation,
)
from app.assistant.tools import (
    build_tool_defs,
    execute_tool,
    is_tool_call_read_only,
    llm_result,
)
from app.db import get_session_factory
from app.models import Admin, AssistantConversation, UpstreamAccount
from app.services.bridge import (
    call_chat,
    ensure_stream_usage,
    estimate_usage,
    extract_reasoning_from_openai_chunk,
    extract_text_from_openai_chunk,
    extract_usage,
    prepare_credential,
    stream_openai_chunks,
)
from app.services.credentials import CredentialError
from app.services.model_caps import caps_from_heuristic, parse_model_records
from app.services.permission_guard import has_permission, permissions_for_admin

Event = tuple[str, dict[str, Any]]
DisconnectCheck = Callable[[], Awaitable[bool]]


@dataclass
class Runtime:
    account: Any
    model: str
    credential: str
    system_prompt: str
    temperature: float
    max_tokens: int
    max_tool_rounds: int
    history_message_limit: int
    supports_vision: bool = False
    context_window: int = 128_000
    sandbox_enabled: bool = False
    sandbox_allow_network: bool = False


def _model_supports_vision(account: UpstreamAccount, model_id: str) -> bool:
    for record in parse_model_records(account.models_json):
        if record.id == model_id:
            return "image" in record.effective().input_modalities
    return "image" in caps_from_heuristic(model_id).input_modalities


def _persist_message(
    conversation_id: str,
    role: str,
    content: str,
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    tool_call_id: str | None = None,
    tool_name: str | None = None,
    meta: dict[str, Any] | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    title_hint: str = "",
) -> tuple[int, str]:
    factory = get_session_factory()
    session = factory()
    try:
        row = append_message(
            session,
            conversation_id,
            role,
            content,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            meta=meta,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        conversation = session.get(AssistantConversation, conversation_id)
        if conversation is not None:
            touch_conversation(session, conversation, title=title_hint or None)
        session.commit()
        return row.id, conversation.title if conversation is not None else ""
    finally:
        session.close()


async def _persist_async(*args: Any, **kwargs: Any) -> tuple[int, str]:
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            return await asyncio.to_thread(_persist_message, *args, **kwargs)
        except OperationalError as error:
            last_error = error
            if attempt < 2:
                await asyncio.sleep(0.25 * (attempt + 1))
    raise last_error or RuntimeError("保存消息失败")


def _load_history(
    conversation_id: str,
    limit: int,
    *,
    admin_id: int,
    permissions: set[str],
    supports_vision: bool,
    extra_skill_slugs: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], set[str], int, bool]:
    factory = get_session_factory()
    session = factory()
    try:
        conv = session.get(AssistantConversation, conversation_id)
        conv_slugs = parse_enabled_skills(getattr(conv, "enabled_skills_json", "[]")) if conv else []
        merged_slugs = list(dict.fromkeys([*conv_slugs, *(extra_skill_slugs or [])]))
        disclosed_skills = resolve_disclosed_skills(session, permissions, merged_slugs)
        allowed_skill_slugs = {item["slug"] for item in disclosed_skills}
        messages = load_llm_messages(
            session,
            conversation_id,
            limit,
            admin_id=admin_id,
            permissions=permissions,
            supports_vision=supports_vision,
            fold_old_tools=True,
        )
        attachments = list_conversation_attachments(session, admin_id, conversation_id)
        summary_until = int(getattr(conv, "summary_until_message_id", 0) or 0) if conv else 0
        has_summary = bool(str(getattr(conv, "context_summary", "") or "").strip()) if conv else False
        return messages, attachments, disclosed_skills, allowed_skill_slugs, summary_until, has_summary
    finally:
        session.close()


def _bind_user_attachments(
    admin_id: int, conversation_id: str, attachment_ids: list[str]
) -> list[dict[str, Any]]:
    if not attachment_ids:
        return []
    factory = get_session_factory()
    session = factory()
    try:
        rows = bind_attachments_to_conversation(
            session,
            admin_id=admin_id,
            conversation_id=conversation_id,
            attachment_ids=attachment_ids,
        )
        session.commit()
        return [attachment_payload(row) for row in rows]
    finally:
        session.close()


async def _prepare_turn(
    admin_id: int,
    *,
    override_account_id: int | None = None,
    override_model: str = "",
) -> tuple[Runtime | None, set[str], str]:
    factory = get_session_factory()
    session = factory()
    try:
        row = settings_row(session)
        if row is None:
            return None, set(), "助手尚未配置"
        admin = session.get(Admin, admin_id)
        if admin is None:
            return None, set(), "账号不存在"
        permissions = permissions_for_admin(session, admin)
        if not row.enabled:
            return None, permissions, "助手已停用"
        target_account_id = override_account_id or row.account_id
        target_model = (override_model or "").strip() or row.model.strip()
        if not target_account_id or not target_model:
            return None, permissions, "尚未选择对话模型"
        if row.system_prompt.strip() in LEGACY_SYSTEM_PROMPTS:
            row.system_prompt = ""
        account = session.get(UpstreamAccount, target_account_id)
        if account is None or account.source not in {"upstream", "agent"}:
            return None, permissions, "所选上游账号不存在"
        if account.status != "active":
            return None, permissions, "所选上游账号已停用"
        try:
            credential = await prepare_credential(account, session)
        except CredentialError as error:
            return None, permissions, error.message
        session.commit()
        runtime = Runtime(
            account=SimpleNamespace(
                id=account.id,
                name=account.name,
                provider=account.provider,
                base_url=account.base_url,
                source=account.source,
                auth_type=account.auth_type,
                header_spoof=account.header_spoof,
            ),
            model=target_model,
            credential=credential,
            system_prompt="" if row.system_prompt.strip() in LEGACY_SYSTEM_PROMPTS else row.system_prompt,
            temperature=float(row.temperature),
            max_tokens=int(row.max_tokens),
            max_tool_rounds=int(row.max_tool_rounds),
            history_message_limit=int(row.history_message_limit),
            supports_vision=_model_supports_vision(account, target_model),
            context_window=model_context_window(account, target_model),
            sandbox_enabled=bool(
                getattr(row, "allow_sandbox", False)
                and sandbox_manager.is_configured()
                and has_permission(permissions, "assistant:sandbox")
            ),
            sandbox_allow_network=bool(getattr(row, "sandbox_allow_network", False)),
        )
        return runtime, permissions, ""
    finally:
        session.close()


def _accumulate_tool_calls(acc: dict[int, dict[str, Any]], raw_calls: Any) -> None:
    if not isinstance(raw_calls, list):
        return
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        raw_index = item.get("index")
        try:
            index = int(raw_index) if raw_index is not None else len(acc)
        except (TypeError, ValueError):
            index = len(acc)
        record = acc.setdefault(
            index,
            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
        )
        if item.get("id"):
            record["id"] = str(item["id"])
        function = item.get("function")
        if isinstance(function, dict):
            name = function.get("name")
            if name:
                record["function"]["name"] = str(name)
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                record["function"]["arguments"] += arguments
            elif isinstance(arguments, dict):
                record["function"]["arguments"] += json.dumps(arguments, ensure_ascii=False)


def _finalize_tool_calls(acc: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for index in sorted(acc):
        record = acc[index]
        function = record.get("function") or {}
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        call_id = str(record.get("id") or "").strip() or f"call_{uuid.uuid4().hex[:12]}"
        arguments = function.get("arguments") or "{}"
        calls.append(
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        )
    return calls


def _arguments_dict(raw: str) -> tuple[dict[str, Any], str]:
    if not raw.strip():
        return {}, ""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}, "工具参数不是合法 JSON"
    if not isinstance(value, dict):
        return {}, "工具参数必须是 JSON 对象"
    return value, ""


def _chunk_choices(chunk: dict[str, Any]) -> list[dict[str, Any]]:
    choices = chunk.get("choices")
    return [item for item in choices if isinstance(item, dict)] if isinstance(choices, list) else []


async def _run_tool_with_progress(
    *,
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    argument_error: str,
    app,
    token: str,
    permissions: set[str],
    admin_id: int,
    conversation_id: str,
    public_origin: str,
    progress_queue: asyncio.Queue[Event],
    allowed_skill_slugs: set[str] | None = None,
    execution_mode: str = "approval",
) -> dict[str, Any]:
    if argument_error:
        return {
            "kind": "result",
            "ok": False,
            "result": None,
            "error": argument_error,
            "summary": argument_error,
            "latency_ms": 0,
            "approval": None,
            "navigate": None,
        }

    async def _on_progress(info: dict[str, Any]) -> None:
        with suppress(asyncio.QueueFull):
            progress_queue.put_nowait(
                (
                    "tool_progress",
                    {
                        "id": call_id,
                        "name": name,
                        "progress": info.get("progress"),
                        "total": info.get("total"),
                        "message": str(info.get("message") or ""),
                    },
                )
            )

    try:
        return await execute_tool(
            app=app,
            token=token,
            permissions=permissions,
            admin_id=admin_id,
            conversation_id=conversation_id,
            tool_call_id=call_id,
            name=name,
            arguments=arguments,
            public_origin=public_origin,
            on_progress=_on_progress,
            allowed_skill_slugs=allowed_skill_slugs,
            execution_mode=execution_mode,
        )
    except Exception as error:  # noqa: BLE001
        return {
            "kind": "result",
            "ok": False,
            "result": None,
            "error": str(error)[:500],
            "summary": f"工具执行失败：{error}",
            "latency_ms": 0,
            "approval": None,
            "navigate": None,
        }


async def run_turn(
    *,
    admin_id: int,
    admin_name: str,
    conversation_id: str,
    user_text: str | None,
    page: dict[str, Any] | None,
    is_disconnected: DisconnectCheck,
    token: str,
    app,
    continuation: bool = False,
    public_origin: str = "",
    attachment_ids: list[str] | None = None,
    skills: list[str] | None = None,
) -> AsyncIterator[Event]:
    factory = get_session_factory()
    session = factory()
    try:
        conversation = get_conversation(session, admin_id, conversation_id)
        settings = settings_row(session, create=False)
        override_account_id = getattr(conversation, "override_account_id", None) if conversation else None
        override_model = (getattr(conversation, "override_model", "") or "") if conversation else ""
        execution_mode = effective_execution_mode(conversation, settings)
    finally:
        session.close()
    if conversation is None:
        yield "error", {"message": "会话不存在或无权访问", "code": "not_found"}
        return

    text = (user_text or "").strip()
    bound_attachments: list[dict[str, Any]] = []
    if not continuation and attachment_ids:
        bound_attachments = await asyncio.to_thread(
            _bind_user_attachments, admin_id, conversation_id, attachment_ids
        )
    if not continuation and not text and not bound_attachments:
        yield "error", {"message": "消息不能为空", "code": "empty_message"}
        return

    runtime, permissions, config_error = await _prepare_turn(
        admin_id,
        override_account_id=override_account_id,
        override_model=override_model,
    )
    if runtime is None:
        yield "error", {"message": config_error or "助手尚未配置", "code": "not_configured"}
        return

    title = conversation.title
    user_message_id: int | None = None
    if not continuation:
        title_source = text or (bound_attachments[0]["filename"] if bound_attachments else "新对话")
        title_hint = conversation_title_from_text(title_source)
        user_meta: dict[str, Any] = {"page": page or {}}
        if bound_attachments:
            user_meta["attachments"] = bound_attachments
        if skills:
            user_meta["skills"] = [s for s in skills if isinstance(s, str) and s.strip()][:5]
        try:
            user_message_id, title = await _persist_async(
                conversation_id,
                "user",
                text,
                meta=user_meta,
                title_hint=title_hint,
            )
        except Exception as error:  # noqa: BLE001
            yield "error", {"message": f"保存消息失败：{error}", "code": "persist_failed"}
            return

    yield "meta", {
        "conversation_id": conversation_id,
        "user_message_id": user_message_id,
        "title": title,
        "model": runtime.model,
        "execution_mode": execution_mode,
        "continuation": continuation,
    }

    try:
        (
            history,
            conv_attachments,
            disclosed_skills,
            allowed_skill_slugs,
            summary_until,
            has_summary,
        ) = await asyncio.to_thread(
            _load_history,
            conversation_id,
            runtime.history_message_limit,
            admin_id=admin_id,
            permissions=permissions,
            supports_vision=runtime.supports_vision,
            extra_skill_slugs=skills,
        )
    except Exception as error:  # noqa: BLE001
        yield "error", {"message": f"读取会话失败：{error}", "code": "history_failed"}
        return

    system_prompt = await asyncio.to_thread(
        build_system_prompt,
        admin_name=admin_name,
        page=page,
        permissions=permissions,
        custom_prompt=runtime.system_prompt,
        attachments=conv_attachments,
        disclosed_skills=disclosed_skills,
        sandbox_enabled=runtime.sandbox_enabled,
        sandbox_network=runtime.sandbox_allow_network,
        execution_mode=execution_mode,
    )
    tool_defs = build_tool_defs(
        has_disclosed_skills=bool(allowed_skill_slugs),
        sandbox_enabled=runtime.sandbox_enabled,
    )
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}, *history]

    # 上下文超阈值自动压缩（持久化到会话）
    est_tokens = estimate_messages_tokens(messages, tool_defs_count=len(tool_defs))
    compacted_now = False
    if est_tokens > int(runtime.context_window * AUTO_COMPACT_THRESHOLD):
        yield "status", {"stage": "compacting", "round": 0}
        compact_session = get_session_factory()()
        try:
            conv_row = compact_session.get(AssistantConversation, conversation_id)
            if conv_row is not None:
                res = await compact_conversation_history(
                    compact_session,
                    conversation=conv_row,
                    runtime=runtime,
                )
                if res.get("compacted"):
                    compact_session.commit()
                    compacted_now = True
                    (
                        history,
                        conv_attachments,
                        disclosed_skills,
                        allowed_skill_slugs,
                        summary_until,
                        has_summary,
                    ) = await asyncio.to_thread(
                        _load_history,
                        conversation_id,
                        runtime.history_message_limit,
                        admin_id=admin_id,
                        permissions=permissions,
                        supports_vision=runtime.supports_vision,
                        extra_skill_slugs=skills,
                    )
                    messages = [{"role": "system", "content": system_prompt}, *history]
                    est_tokens = estimate_messages_tokens(messages, tool_defs_count=len(tool_defs))
        except Exception:  # noqa: BLE001
            compact_session.rollback()
        finally:
            compact_session.close()

    yield "context", context_stats_payload(
        estimated_tokens=est_tokens,
        context_window=runtime.context_window,
        has_summary=has_summary,
        summary_until_id=summary_until,
        compacted=compacted_now,
    )

    total_prompt_tokens = 0
    total_completion_tokens = 0
    final_saved = False
    failed_call_counts: dict[tuple[str, str], int] = {}

    for round_index in range(max(1, runtime.max_tool_rounds)):
        if await is_disconnected():
            return
        # 单轮内实时 Token 预算防爆
        messages, round_est, trimmed_in_round = enforce_in_round_budget(
            messages, runtime.context_window, tool_defs_count=len(tool_defs)
        )
        if trimmed_in_round or round_index > 0:
            yield "context", context_stats_payload(
                estimated_tokens=round_est,
                context_window=runtime.context_window,
                has_summary=has_summary,
                summary_until_id=summary_until,
                compacted=False,
            )
        yield "status", {"stage": "thinking", "round": round_index + 1}
        tool_acc: dict[int, dict[str, Any]] = {}
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        finish_reason = ""
        round_prompt = 0
        round_completion = 0
        try:
            extra: dict[str, Any] = {"temperature": runtime.temperature}
            if runtime.max_tokens > 0:
                extra["max_tokens"] = runtime.max_tokens
            extra["tools"] = tool_defs
            extra["tool_choice"] = "auto"
            extra = ensure_stream_usage(extra)
            stream = await call_chat(
                runtime.account,
                messages,
                runtime.model,
                True,
                extra,
                runtime.credential,
            )
            async for chunk in stream_openai_chunks(stream):
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("error"):
                    raise RuntimeError(str(chunk.get("error")))
                usage = extract_usage(chunk)
                if usage[0] is not None:
                    round_prompt = int(usage[0])
                if usage[1] is not None:
                    round_completion = int(usage[1])
                for choice in _chunk_choices(chunk):
                    delta = choice.get("delta") or {}
                    reasoning = extract_reasoning_from_openai_chunk(chunk)
                    if reasoning and not text_parts:
                        reasoning_parts.append(reasoning)
                        yield "reasoning", {"delta": reasoning}
                    content = extract_text_from_openai_chunk(chunk)
                    if content:
                        if not text_parts:
                            yield "status", {"stage": "writing", "round": round_index + 1}
                        text_parts.append(content)
                        yield "text", {"delta": content}
                    _accumulate_tool_calls(tool_acc, delta.get("tool_calls"))
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                if await is_disconnected():
                    partial = "".join(text_parts)
                    if partial or reasoning_parts:
                        await _persist_async(
                            conversation_id,
                            "assistant",
                            partial,
                            meta={"interrupted": True, "reasoning": "".join(reasoning_parts)},
                        )
                    return
        except asyncio.CancelledError:
            partial = "".join(text_parts)
            if partial or reasoning_parts:
                with suppress(Exception):
                    await _persist_async(
                        conversation_id,
                        "assistant",
                        partial,
                        meta={"interrupted": True, "reasoning": "".join(reasoning_parts)},
                    )
            raise
        except Exception as error:  # noqa: BLE001
            message = str(error).strip() or type(error).__name__
            await _persist_async(
                conversation_id,
                "assistant",
                "",
                meta={"error": message[:1000]},
            )
            yield "error", {"message": f"模型调用失败：{message[:500]}", "code": "upstream_error"}
            return

        total_prompt_tokens += round_prompt
        total_completion_tokens += round_completion
        assistant_text = "".join(text_parts)
        assistant_reasoning = "".join(reasoning_parts)
        calls = _finalize_tool_calls(tool_acc)

        if calls:
            await _persist_async(
                conversation_id,
                "assistant",
                assistant_text,
                tool_calls=calls,
                meta={"reasoning": assistant_reasoning} if assistant_reasoning else {},
            )
            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": assistant_text or None,
                "tool_calls": calls,
            }
            if assistant_reasoning:
                assistant_message["reasoning_content"] = assistant_reasoning
            messages.append(assistant_message)

            parsed_calls: list[tuple[dict[str, Any], str, dict[str, Any], str]] = []
            for call in calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                raw_arguments = str(function.get("arguments") or "{}")
                arguments, argument_error = _arguments_dict(raw_arguments)
                parsed_calls.append((call, name, arguments, argument_error))

            can_parallel = len(parsed_calls) > 1 and all(
                (not arg_err) and is_tool_call_read_only(app, permissions, name, args)
                for _call, name, args, arg_err in parsed_calls
            )

            if can_parallel:
                progress_queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=256)
                for call, name, arguments, _arg_err in parsed_calls:
                    yield "tool_call", {
                        "id": call["id"],
                        "name": name,
                        "arguments": arguments,
                        "api_id": arguments.get("api_id") if name == "api_call" else None,
                    }
                yield "status", {"stage": "tool", "name": f"并行执行 {len(parsed_calls)} 项查询"}
                tasks = [
                    asyncio.create_task(
                        _run_tool_with_progress(
                            call_id=call["id"],
                            name=name,
                            arguments=arguments,
                            argument_error=arg_err,
                            app=app,
                            token=token,
                            permissions=permissions,
                            admin_id=admin_id,
                            conversation_id=conversation_id,
                            public_origin=public_origin,
                            progress_queue=progress_queue,
                            allowed_skill_slugs=allowed_skill_slugs,
                            execution_mode=execution_mode,
                        )
                    )
                    for call, name, arguments, arg_err in parsed_calls
                ]
                pending_tasks = set(tasks)
                while pending_tasks:
                    queue_get = asyncio.create_task(progress_queue.get())
                    done, _ = await asyncio.wait(
                        pending_tasks | {queue_get}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if queue_get in done:
                        yield queue_get.result()
                    else:
                        queue_get.cancel()
                        with suppress(asyncio.CancelledError):
                            await queue_get
                    pending_tasks -= done
                while not progress_queue.empty():
                    yield progress_queue.get_nowait()

                for (call, name, _arguments, _arg_err), task in zip(parsed_calls, tasks, strict=True):
                    outcome = task.result()
                    yield "tool_result", {
                        "id": call["id"],
                        "name": name,
                        "ok": bool(outcome.get("ok")),
                        "summary": outcome.get("summary") or "",
                        "result": outcome.get("result"),
                        "error": outcome.get("error") or "",
                        "latency_ms": int(outcome.get("latency_ms") or 0),
                        "kind": outcome.get("kind") or "result",
                    }
                    tool_content = (
                        llm_result(
                            outcome.get("result"),
                            admin_id=admin_id,
                            conversation_id=conversation_id,
                            tool_name=name,
                            untrusted=bool(outcome.get("untrusted")),
                            raw_full=outcome.get("raw_result"),
                        )
                        if outcome.get("ok")
                        else json.dumps({"error": outcome.get("error") or "工具执行失败"}, ensure_ascii=False)
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "name": name,
                            "content": tool_content,
                        }
                    )
                    await _persist_async(
                        conversation_id,
                        "tool",
                        tool_content,
                        tool_call_id=call["id"],
                        tool_name=name,
                        meta={
                            "ok": bool(outcome.get("ok")),
                            "result": outcome.get("result"),
                            "summary": outcome.get("summary") or "",
                            "error": outcome.get("error") or "",
                            "latency_ms": int(outcome.get("latency_ms") or 0),
                            "kind": outcome.get("kind") or "result",
                        },
                    )
                continue

            awaiting_approval = False
            for _call_index, (call, name, arguments, argument_error) in enumerate(parsed_calls):
                if awaiting_approval:
                    # 若后续也是写操作且需要审批，一并生成审批卡片支持批量审批；
                    # 若后续是只读操作，则跳过（保证读在写审批之后执行，避免读到旧数据）。
                    if not argument_error and not is_tool_call_read_only(app, permissions, name, arguments) and name in {"api_call", "mcp_call", "sandbox_exec"}:
                        yield "tool_call", {
                            "id": call["id"],
                            "name": name,
                            "arguments": arguments,
                            "api_id": arguments.get("api_id") if name == "api_call" else None,
                        }
                        progress_queue = asyncio.Queue(maxsize=32)
                        next_outcome = await _run_tool_with_progress(
                            call_id=call["id"],
                            name=name,
                            arguments=arguments,
                            argument_error=argument_error,
                            app=app,
                            token=token,
                            permissions=permissions,
                            admin_id=admin_id,
                            conversation_id=conversation_id,
                            public_origin=public_origin,
                            progress_queue=progress_queue,
                            allowed_skill_slugs=allowed_skill_slugs,
                            execution_mode=execution_mode,
                        )
                        if next_outcome.get("kind") == "approval":
                            yield "approval_required", {
                                "tool_call_id": call["id"],
                                "approval": next_outcome.get("approval") or {},
                            }
                            continue
                    skipped_message = "前一个写操作等待审批，本次调用未执行"
                    skipped_content = json.dumps({"error": skipped_message}, ensure_ascii=False)
                    await _persist_async(
                        conversation_id,
                        "tool",
                        skipped_content,
                        tool_call_id=call["id"],
                        tool_name=name,
                        meta={
                            "ok": False,
                            "result": None,
                            "summary": skipped_message,
                            "error": skipped_message,
                            "latency_ms": 0,
                            "kind": "result",
                            "skipped": True,
                        },
                    )
                    yield "tool_result", {
                        "id": call["id"],
                        "name": name,
                        "ok": False,
                        "summary": skipped_message,
                        "result": None,
                        "error": skipped_message,
                        "latency_ms": 0,
                        "kind": "result",
                        "skipped": True,
                    }
                    continue

                yield "tool_call", {
                    "id": call["id"],
                    "name": name,
                    "arguments": arguments if not argument_error else {},
                    "api_id": arguments.get("api_id") if name == "api_call" else None,
                }
                call_sig = (name, json.dumps(arguments, sort_keys=True, ensure_ascii=False)) if not argument_error else None
                if call_sig is not None and failed_call_counts.get(call_sig, 0) >= 2:
                    outcome = {
                        "kind": "result",
                        "ok": False,
                        "result": None,
                        "error": f"已阻止重复调用：工具 {name} 使用相同参数已连续失败多次，请更换参数或调整方案后再试。",
                        "summary": f"已阻止重复调用 {name}",
                        "latency_ms": 0,
                        "approval": None,
                        "navigate": None,
                    }
                else:
                    if not argument_error:
                        yield "status", {"stage": "tool", "name": name}
                    progress_queue = asyncio.Queue(maxsize=256)
                    task = asyncio.create_task(
                        _run_tool_with_progress(
                            call_id=call["id"],
                            name=name,
                            arguments=arguments,
                            argument_error=argument_error,
                            app=app,
                            token=token,
                            permissions=permissions,
                            admin_id=admin_id,
                            conversation_id=conversation_id,
                            public_origin=public_origin,
                            progress_queue=progress_queue,
                            allowed_skill_slugs=allowed_skill_slugs,
                            execution_mode=execution_mode,
                        )
                    )
                    while not task.done():
                        queue_get = asyncio.create_task(progress_queue.get())
                        done, _ = await asyncio.wait(
                            {task, queue_get}, return_when=asyncio.FIRST_COMPLETED
                        )
                        if queue_get in done:
                            yield queue_get.result()
                        else:
                            queue_get.cancel()
                            with suppress(asyncio.CancelledError):
                                await queue_get
                    while not progress_queue.empty():
                        yield progress_queue.get_nowait()
                    outcome = task.result()
                    if call_sig is not None:
                        if outcome.get("ok"):
                            failed_call_counts.pop(call_sig, None)
                        else:
                            failed_call_counts[call_sig] = failed_call_counts.get(call_sig, 0) + 1

                if outcome.get("kind") == "approval":
                    approval = outcome.get("approval") or {}
                    yield "approval_required", {
                        "tool_call_id": call["id"],
                        "approval": approval,
                    }
                    awaiting_approval = True
                    continue

                yield "tool_result", {
                    "id": call["id"],
                    "name": name,
                    "ok": bool(outcome.get("ok")),
                    "summary": outcome.get("summary") or "",
                    "result": outcome.get("result"),
                    "error": outcome.get("error") or "",
                    "latency_ms": int(outcome.get("latency_ms") or 0),
                    "kind": outcome.get("kind") or "result",
                }
                if outcome.get("invalidate"):
                    yield "invalidate", {"keys": outcome["invalidate"]}
                if outcome.get("navigate"):
                    yield "navigate", {
                        "path": outcome["navigate"],
                        "title": (outcome.get("result") or {}).get("title", ""),
                    }
                tool_content = (
                    llm_result(
                        outcome.get("result"),
                        admin_id=admin_id,
                        conversation_id=conversation_id,
                        tool_name=name,
                        untrusted=bool(outcome.get("untrusted")),
                        raw_full=outcome.get("raw_result"),
                    )
                    if (outcome.get("ok") or outcome.get("result") is not None)
                    else json.dumps({"error": outcome.get("error") or "工具执行失败"}, ensure_ascii=False)
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "name": name,
                        "content": tool_content,
                    }
                )
                await _persist_async(
                    conversation_id,
                    "tool",
                    tool_content,
                    tool_call_id=call["id"],
                    tool_name=name,
                    meta={
                        "ok": bool(outcome.get("ok")),
                        "result": outcome.get("result"),
                        "summary": outcome.get("summary") or "",
                        "error": outcome.get("error") or "",
                        "latency_ms": int(outcome.get("latency_ms") or 0),
                        "kind": outcome.get("kind") or "result",
                    },
                )
            if awaiting_approval:
                yield "done", {
                    "conversation_id": conversation_id,
                    "message_id": None,
                    "title": title,
                    "awaiting_approval": True,
                }
                return
            continue

        assistant_text = assistant_text.strip()
        if not assistant_text:
            assistant_text = "模型没有返回可显示的内容，请换个说法再试。"
            yield "text", {"delta": assistant_text}
        prompt_tokens = total_prompt_tokens
        completion_tokens = total_completion_tokens
        if not prompt_tokens and not completion_tokens:
            with suppress(Exception):
                prompt_tokens, completion_tokens, _total = await estimate_usage(
                    runtime.model, messages, assistant_text
                )
        message_id, _title = await _persist_async(
            conversation_id,
            "assistant",
            assistant_text,
            meta={
                "reasoning": assistant_reasoning,
                "finish_reason": finish_reason,
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                },
            },
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        final_saved = True
        yield "usage", {
            "prompt_tokens": int(prompt_tokens or 0),
            "completion_tokens": int(completion_tokens or 0),
        }
        yield "done", {
            "conversation_id": conversation_id,
            "message_id": message_id,
            "title": title,
            "awaiting_approval": False,
        }
        break

    if not final_saved:
        message = "工具调用轮次已达上限，请缩小任务范围或继续追问。"
        await _persist_async(
            conversation_id,
            "assistant",
            message,
            meta={"error": message},
        )
        yield "text", {"delta": message}
        yield "error", {"message": message, "code": "tool_round_limit"}
