"""Token 预算感知的 Agent 上下文管理与自动/手动摘要压缩引擎。

职责：
1. 读取所选模型的有效 `context_window`（来自 `model_caps`）；
2. 准确估算系统提示词 + 历史消息 + 工具输出 + 多模态图片的 Token 消耗；
3. 自动 / 手动将超阈值历史对话压缩为结构化 `<conversation_summary>` 并持久化到会话；
4. 在单轮多步工具调用循环内做实时 Token 预算防爆（逐轮折叠较早的工具输出，保留 output_id）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AssistantConversation, AssistantMessage, UpstreamAccount
from app.services.bridge import call_chat, extract_text_from_openai_chunk, stream_openai_chunks
from app.services.model_caps import caps_from_heuristic, parse_model_records

AUTO_COMPACT_THRESHOLD = 0.72
IN_ROUND_BUDGET_RATIO = 0.85
KEEP_RECENT_TURNS = 6
MIN_CONTEXT_WINDOW = 8192
MAX_CONTEXT_WINDOW = 1_000_000
IMAGE_TOKEN_ESTIMATE = 768

_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")

_COMPACT_SYSTEM_PROMPT = """你是对话上下文压缩助手。请把下面的历史对话压缩成一份简洁、高密度的中文结构化摘要，供后续 AI 助手无缝继续工作。
必须保留：
1. 用户的核心目标、偏好与约束条件；
2. 已查到的关键事实、实体 ID（如 job_id、site_id、account_id、kb_id、attachment_id、skill slug）、URL 与结果结论；
3. 已执行的写操作及审批结果；
4. 尚未完成的待办或下一步线索。
要求：控制在 1200 字以内，使用清晰的分点列表，只输出摘要正文，不要输出开场白或套话。"""


def model_context_window(account: UpstreamAccount | None, model_id: str) -> int:
    cleaned = (model_id or "").strip()
    if account is not None and cleaned:
        for record in parse_model_records(account.models_json):
            if record.id == cleaned:
                window = record.effective().context_window
                if window and window > 0:
                    return max(MIN_CONTEXT_WINDOW, min(int(window), MAX_CONTEXT_WINDOW))
    if cleaned:
        window = caps_from_heuristic(cleaned).context_window
        if window and window > 0:
            return max(MIN_CONTEXT_WINDOW, min(int(window), MAX_CONTEXT_WINDOW))
    return 128_000


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk_count = len(_CJK_RE.findall(text))
    other_count = max(0, len(text) - cjk_count)
    # 中文约 1.5 字/token，英文/符号约 4 字符/token
    return max(1, int(cjk_count / 1.5 + other_count / 4.0))


def estimate_message_tokens(message: dict[str, Any]) -> int:
    tokens = 6  # role / message framing overhead
    content = message.get("content")
    if isinstance(content, str):
        tokens += estimate_text_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                tokens += estimate_text_tokens(str(part.get("text") or ""))
            elif part.get("type") == "image_url":
                tokens += IMAGE_TOKEN_ESTIMATE
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        tokens += estimate_text_tokens(reasoning)
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        tokens += estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False, default=str))
    return tokens


def estimate_messages_tokens(messages: list[dict[str, Any]], *, tool_defs_count: int = 0) -> int:
    total = sum(estimate_message_tokens(msg) for msg in messages)
    # 每个工具 schema 定义约占 160 tokens
    total += tool_defs_count * 160
    return total


def context_stats_payload(
    *,
    estimated_tokens: int,
    context_window: int,
    has_summary: bool,
    summary_until_id: int = 0,
    compacted: bool = False,
) -> dict[str, Any]:
    window = max(MIN_CONTEXT_WINDOW, int(context_window or 128_000))
    ratio = round(min(1.0, max(0.0, estimated_tokens / window)), 4)
    return {
        "estimated_tokens": int(estimated_tokens),
        "context_window": window,
        "usage_ratio": ratio,
        "has_summary": bool(has_summary),
        "summary_until_message_id": int(summary_until_id or 0),
        "compacted": bool(compacted),
    }


def _fold_tool_text(content: str, tool_name: str, max_chars: int = 360) -> str:
    if len(content) <= max_chars + 120:
        return content
    output_hint = ""
    match = re.search(r"out_[0-9a-f]{16}", content)
    if match:
        output_hint = f"（完整结果仍可用 read_output 读取 {match.group(0)}）"
    return f"[单轮预算保护：已折叠较早工具输出 {tool_name or 'tool'}，原长度 {len(content)} 字符{output_hint}]\n{content[:max_chars]}…"


def enforce_in_round_budget(
    messages: list[dict[str, Any]],
    context_window: int,
    *,
    tool_defs_count: int = 8,
) -> tuple[list[dict[str, Any]], int, bool]:
    """在单轮多步工具循环内实时检查预算；超限时优先折叠较早的 tool 输出，保留最近一轮完整结果。"""
    budget = int(max(MIN_CONTEXT_WINDOW, context_window) * IN_ROUND_BUDGET_RATIO)
    est = estimate_messages_tokens(messages, tool_defs_count=tool_defs_count)
    if est <= budget:
        return messages, est, False

    tool_indices = [idx for idx, msg in enumerate(messages) if msg.get("role") == "tool"]
    # 保护最后 2 条 tool 输出（当前刚拿到的结果）
    foldable = tool_indices[:-2] if len(tool_indices) > 2 else []
    trimmed = False
    for idx in foldable:
        msg = messages[idx]
        content = msg.get("content")
        if isinstance(content, str) and len(content) > 480:
            msg["content"] = _fold_tool_text(content, str(msg.get("name") or ""))
            trimmed = True
            est = estimate_messages_tokens(messages, tool_defs_count=tool_defs_count)
            if est <= budget:
                return messages, est, trimmed

    # 若仍然超限，把历史 reasoning_content 清空（不影响工具链协议完整性）
    for msg in messages[:-2]:
        if msg.get("role") == "assistant" and msg.get("reasoning_content"):
            msg.pop("reasoning_content", None)
            trimmed = True
            est = estimate_messages_tokens(messages, tool_defs_count=tool_defs_count)
            if est <= budget:
                return messages, est, trimmed

    return messages, est, trimmed


def _fallback_summary(existing_summary: str, rows: list[AssistantMessage]) -> str:
    lines: list[str] = []
    if existing_summary.strip():
        lines.append(existing_summary.strip()[:1200])
    for row in rows:
        if row.role == "user" and row.content.strip():
            lines.append(f"- 用户：{row.content.strip()[:220]}")
        elif row.role == "assistant" and row.content.strip():
            lines.append(f"- 助手：{row.content.strip()[:260]}")
        elif row.role == "tool" and row.tool_name:
            lines.append(f"- 工具 {row.tool_name}：{row.content.strip()[:160]}")
    text = "\n".join(lines)
    return text[-2400:]


async def compact_conversation_history(
    db: Session,
    *,
    conversation: AssistantConversation,
    runtime: Any | None,
    keep_recent_messages: int = KEEP_RECENT_TURNS,
    force: bool = False,
) -> dict[str, Any]:
    """把会话中较早的消息压缩为 `<conversation_summary>` 并持久化到数据库。"""
    current_watermark = int(getattr(conversation, "summary_until_message_id", 0) or 0)
    existing_summary = str(getattr(conversation, "context_summary", "") or "").strip()

    rows = db.scalars(
        select(AssistantMessage)
        .where(
            AssistantMessage.conversation_id == conversation.id,
            AssistantMessage.id > current_watermark,
        )
        .order_by(AssistantMessage.id.asc())
    ).all()

    # 找到可安全切分的边界：必须切在 user 消息之前，避免拆断 assistant(tool_calls)+tool 对
    user_indices = [idx for idx, item in enumerate(rows) if item.role == "user"]
    keep_users = 2 if force else max(2, keep_recent_messages // 2)
    if len(user_indices) <= keep_users:
        return {
            "compacted": False,
            "reason": "当前对话较短，无需压缩",
            "summary_until_message_id": current_watermark,
            "summary": existing_summary,
        }

    split_idx = user_indices[-keep_users]
    to_compact = rows[:split_idx]
    if not to_compact:
        return {
            "compacted": False,
            "reason": "没有可压缩的早期消息",
            "summary_until_message_id": current_watermark,
            "summary": existing_summary,
        }

    transcript_lines: list[str] = []
    if existing_summary:
        transcript_lines.append(f"【已有早期摘要】\n{existing_summary}\n")
    transcript_lines.append("【新增待压缩对话】")
    for row in to_compact:
        if row.role == "user":
            transcript_lines.append(f"用户：{row.content.strip()[:800]}")
        elif row.role == "assistant":
            if row.content.strip():
                transcript_lines.append(f"助手：{row.content.strip()[:800]}")
        elif row.role == "tool":
            transcript_lines.append(f"工具({row.tool_name or 'tool'})：{row.content.strip()[:400]}")
    transcript = "\n".join(transcript_lines)[-12000:]

    new_summary = ""
    if runtime is not None:
        try:
            stream = await call_chat(
                runtime.account,
                [
                    {"role": "system", "content": _COMPACT_SYSTEM_PROMPT},
                    {"role": "user", "content": transcript},
                ],
                runtime.model,
                True,
                {"temperature": 0.2, "max_tokens": 1200},
                runtime.credential,
            )
            parts: list[str] = []
            async for chunk in stream_openai_chunks(stream):
                if not isinstance(chunk, dict) or chunk.get("error"):
                    continue
                delta = extract_text_from_openai_chunk(chunk)
                if delta:
                    parts.append(delta)
            new_summary = "".join(parts).strip()[:3000]
        except Exception:  # noqa: BLE001 - 压缩调用失败时降级为确定性摘要
            new_summary = ""

    if not new_summary:
        new_summary = _fallback_summary(existing_summary, to_compact)

    new_watermark = int(to_compact[-1].id)
    conversation.context_summary = new_summary
    conversation.summary_until_message_id = new_watermark
    db.flush()
    return {
        "compacted": True,
        "compacted_messages": len(to_compact),
        "summary_until_message_id": new_watermark,
        "summary": new_summary,
    }
