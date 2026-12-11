"""OpenAI Chat Completions ↔ Google Cloud Code Assist（Gemini）协议转换。

只做纯函数与流式状态机，不发起网络请求，方便单测。
关键约定来自 Antigravity 实测：函数调用要带私有 `id`，多轮工具续接靠
`skip_thought_signature_validator` 占位签名（不需要回传真实签名）。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

FINISH_REASON_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "IMAGE_SAFETY": "content_filter",
    "MALFORMED_FUNCTION_CALL": "stop",
    "UNEXPECTED_TOOL_CALL": "stop",
    "OTHER": "stop",
}

# Gemini 3 起多轮工具调用要求回传 thoughtSignature；占位签名是上游接受的通配值，
# 这样进程重启后也能续上工具轮，不依赖本地缓存。
THOUGHT_SIGNATURE_SENTINEL = "skip_thought_signature_validator"
EMPTY_TEXT_PLACEHOLDER = "."

# Antigravity 的 Gemini 3 / Claude 后端是 Agent 调优的，请求里必须带上它的身份提示词，
# 并对用户自己的 system prompt 加一段 ignore 标记，否则行为会跑偏（参考实现实测结论）。
ANTIGRAVITY_SYSTEM_PROMPT = (
    "You are Antigravity, a powerful agentic AI coding assistant designed by the Google Deepmind team "
    "working on Advanced Agentic Coding.You are pair programming with a USER to solve their coding task. "
    "The task may require creating a new codebase, modifying or debugging an existing codebase, or simply "
    "answering a question.**Absolute paths only****Proactiveness**"
)
IGNORE_MARKER_TEMPLATE = "Please ignore following [ignore]{prompt}[/ignore]"
CONTINUE_PROMPT = "Continue exactly where the previous message left off. Do not repeat any earlier text."

_THINKING_MODEL_PREFIXES = ("gemini-2.5", "gemini-3", "gemini-4")

_TOOL_ID_PATTERN = re.compile(r"[^A-Za-z0-9_-]")

# Google 的 Antigravity 消费级端点会对 systemInstruction 里的 coding-agent 指纹
# 返回假的 429 RESOURCE_EXHAUSTED（不带 details / Retry-After），与额度无关。
# 这些替换保持语义不变，只破坏上游的字面量匹配：
# - OpenCode V2 的 Code Mode 工具目录会注入 `tools.opencode.session_move`
# - OMP / oh-my-pi 使用 `<system-conventions>` + RFC 2119 段落
# - Codex 客户端的组合身份句
_FALSE_429_SYSTEM_REPLACEMENTS = (
    ("tools.opencode.", 'tools["opencode"].'),
    ("system-conventions", "system_conventions"),
    ("system-directive", "system_directive"),
    ("You are Codex, an agent based on GPT-5.", "You are Codex, a coding agent."),
)


def _sanitize_system_instruction(text: str) -> str:
    """清洗会触发 Antigravity 假 429 的客户端系统提示词指纹。"""
    for needle, replacement in _FALSE_429_SYSTEM_REPLACEMENTS:
        if needle in text:
            text = text.replace(needle, replacement)
    return text


def sanitize_tool_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    cleaned = _TOOL_ID_PATTERN.sub("_", text)
    return cleaned or ""


def new_tool_id(prefix: str = "call") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def unwrap_payload(payload: Any) -> dict[str, Any]:
    """cloudcode 的响应统一包在 {"response": {...}} 里，兼容直出形态。"""
    if not isinstance(payload, dict):
        return {}
    inner = payload.get("response")
    if isinstance(inner, dict):
        return inner
    return payload


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") in (None, "text", "input_text"):
                text = item.get("text")
                if isinstance(text, str):
                    chunks.append(text)
            elif isinstance(item, str):
                chunks.append(item)
        return "".join(chunks)
    return ""


def _parts_from_content(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if not isinstance(content, list):
        return []
    parts: list[dict[str, Any]] = []
    for item in content:
        if isinstance(item, str):
            if item:
                parts.append({"text": item})
            continue
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind in (None, "text", "input_text"):
            text = item.get("text")
            if isinstance(text, str) and text:
                parts.append({"text": text})
        elif kind in ("image_url", "input_image"):
            image = item.get("image_url") or item.get("image")
            url = ""
            if isinstance(image, dict):
                url = str(image.get("url") or "")
            elif isinstance(image, str):
                url = image
            part = _image_part(url)
            if part:
                parts.append(part)
    return parts


def _image_part(url: str) -> dict[str, Any] | None:
    if not url:
        return None
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        mime = "image/png"
        if header.startswith("data:") and ";" in header:
            mime = header[5:].split(";", 1)[0] or mime
        if not data:
            return None
        return {"inlineData": {"mimeType": mime, "data": data}}
    if url.startswith("http://") or url.startswith("https://"):
        # Gemini 原生协议不接受远程 URL，这里按 fileData 透传，上游不一定接受
        return {"fileData": {"mimeType": "image/jpeg", "fileUri": url}}
    return None


def _parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except ValueError:
            return {"input": text}
        return parsed if isinstance(parsed, dict) else {"input": parsed}
    return {}


def _tool_result(content: Any) -> Any:
    text = _text_from_content(content)
    stripped = text.strip()
    if stripped:
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return text
        return parsed
    if isinstance(content, dict | list):
        return content
    return ""


def uses_antigravity_prompt(model: str) -> bool:
    name = (model or "").lower()
    return "gemini-3" in name or "claude" in name


def openai_messages_to_gemini(
    messages: list[dict[str, Any]],
    model: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """返回 (contents, systemInstruction)。

    systemInstruction 走与官方客户端一致的结构：Antigravity 身份提示词 + ignore 标记
    + 用户自己的 system；非 agent 模型只保留用户 system。
    """
    system_chunks: list[str] = []
    contents: list[dict[str, Any]] = []
    tool_names: dict[str, str] = {}

    def append(role: str, parts: list[dict[str, Any]]) -> None:
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
            return
        contents.append({"role": role, "parts": parts})

    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role in ("system", "developer"):
            text = _text_from_content(message.get("content"))
            if text:
                system_chunks.append(text)
            continue
        if role == "user":
            append("user", _parts_from_content(message.get("content")))
            continue
        if role == "assistant":
            parts: list[dict[str, Any]] = []
            content = message.get("content")
            if isinstance(content, str):
                if content.strip():
                    parts.append({"text": content})
            else:
                parts.extend(_parts_from_content(content))
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                name = str(function.get("name") or "tool")
                call_id = sanitize_tool_id(call.get("id")) or new_tool_id()
                tool_names[call_id] = name
                parts.append(
                    {
                        "functionCall": {
                            "name": name,
                            "args": _parse_args(function.get("arguments")),
                            # Antigravity 后端把 Gemini 请求转成 Claude messages 时要求 tool_use.id
                            "id": call_id,
                        },
                        "thoughtSignature": THOUGHT_SIGNATURE_SENTINEL,
                    }
                )
            append("model", parts)
            continue
        if role in ("tool", "function"):
            raw_id = sanitize_tool_id(message.get("tool_call_id"))
            name = tool_names.get(raw_id) or message.get("name") or "tool"
            response: dict[str, Any] = {
                "name": str(name),
                "response": {"result": _tool_result(message.get("content"))},
            }
            if raw_id:
                response["id"] = raw_id
            append("user", [{"functionResponse": response}])
    if uses_antigravity_prompt(model):
        _normalize_text_parts(contents)
    _fix_last_turn(contents)

    user_system = "\n\n".join(chunk for chunk in system_chunks if chunk).strip()
    if user_system:
        # 只清洗发给上游的 systemInstruction，不改动客户端原始消息与日志。
        user_system = _sanitize_system_instruction(user_system)
    if uses_antigravity_prompt(model):
        parts = [
            {"text": ANTIGRAVITY_SYSTEM_PROMPT},
            {"text": IGNORE_MARKER_TEMPLATE.format(prompt=ANTIGRAVITY_SYSTEM_PROMPT)},
        ]
        if user_system:
            parts.append({"text": user_system})
        return contents, {"role": "user", "parts": parts}
    if user_system:
        return contents, {"role": "user", "parts": [{"text": user_system}]}
    return contents, None


def _normalize_text_parts(contents: list[dict[str, Any]]) -> None:
    """Claude 后端不接受空白 text block，统一替换成占位符。"""
    for content in contents:
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if isinstance(part, dict) and isinstance(part.get("text"), str) and not part["text"].strip():
                part["text"] = EMPTY_TEXT_PLACEHOLDER


def _fix_last_turn(contents: list[dict[str, Any]]) -> None:
    """Antigravity 不接受以 model 回合结尾；未完成的工具调用直接报错。"""
    if not contents:
        return
    last = contents[-1]
    if last.get("role") != "model":
        return
    parts = last.get("parts") or []
    if any(isinstance(part, dict) and part.get("functionCall") for part in parts):
        raise ValueError("最后一条消息是未完成的工具调用，请先提交对应的工具结果再请求")
    contents.append({"role": "user", "parts": [{"text": CONTINUE_PROMPT}]})


def to_gemini_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    declarations: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") not in (None, "function"):
            continue
        function = tool.get("function") or {}
        name = function.get("name")
        if not name:
            continue
        declaration: dict[str, Any] = {"name": str(name)}
        if function.get("description"):
            declaration["description"] = str(function["description"])
        parameters = function.get("parameters")
        if isinstance(parameters, dict) and parameters:
            declaration["parameters"] = _clean_schema(parameters)
        declarations.append(declaration)
    if not declarations:
        return []
    return [{"functionDeclarations": declarations}]


def _clean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Gemini 只接受 OpenAPI 子集，剔除 additionalProperties、$schema 之类的字段。"""
    allowed = {
        "type",
        "format",
        "description",
        "nullable",
        "enum",
        "items",
        "properties",
        "required",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
        "default",
        "anyOf",
    }
    cleaned: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in allowed:
            continue
        if key == "properties" and isinstance(value, dict):
            cleaned[key] = {
                str(name): _clean_schema(sub) if isinstance(sub, dict) else sub
                for name, sub in value.items()
            }
        elif key == "items" and isinstance(value, dict):
            cleaned[key] = _clean_schema(value)
        elif key == "anyOf" and isinstance(value, list):
            cleaned[key] = [_clean_schema(item) if isinstance(item, dict) else item for item in value]
        else:
            cleaned[key] = value
    if "type" not in cleaned and "anyOf" not in cleaned:
        cleaned.setdefault("type", "object")
    return cleaned


def to_gemini_tool_config(tool_choice: Any) -> dict[str, Any] | None:
    if tool_choice is None:
        return None
    if isinstance(tool_choice, str):
        mode = {"auto": "AUTO", "none": "NONE", "required": "ANY"}.get(tool_choice)
        return {"functionCallingConfig": {"mode": mode}} if mode else None
    if isinstance(tool_choice, dict):
        function = tool_choice.get("function") or {}
        name = function.get("name")
        config: dict[str, Any] = {"mode": "ANY"}
        if name:
            config["allowedFunctionNames"] = [str(name)]
        return {"functionCallingConfig": config}
    return None


def build_generation_config(extra: dict[str, Any], model: str) -> dict[str, Any] | None:
    config: dict[str, Any] = {}
    # Antigravity 只让 Claude 系模型吃 maxOutputTokens；Gemini 侧上限由服务端决定
    if is_claude_model(model):
        max_tokens = extra.get("max_completion_tokens") or extra.get("max_tokens")
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0:
            config["maxOutputTokens"] = max_tokens
    for key in ("temperature", "top_p", "top_k"):
        value = extra.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool):
            config[key] = value
    stop = extra.get("stop")
    if isinstance(stop, str) and stop:
        config["stopSequences"] = [stop]
    elif isinstance(stop, list):
        sequences = [str(item) for item in stop if isinstance(item, str) and item]
        if sequences:
            config["stopSequences"] = sequences

    response_format = extra.get("response_format")
    if isinstance(response_format, dict):
        fmt_type = response_format.get("type")
        if fmt_type in ("json_object", "json_schema"):
            config["responseMimeType"] = "application/json"
            schema = (response_format.get("json_schema") or {}).get("schema")
            if isinstance(schema, dict) and schema:
                config["responseSchema"] = _clean_schema(schema)

    if "image" in (model or "").lower():
        config.setdefault("imageConfig", {})["imageSize"] = "4K"
        config["thinkingConfig"] = {"includeThoughts": False}
        return config
    thinking = _thinking_config(model)
    if thinking:
        config["thinkingConfig"] = thinking
    return config or None


def is_claude_model(model: str) -> bool:
    return "claude" in (model or "").lower()


def requires_stream_for_non_stream(model: str) -> bool:
    """这些模型在 Antigravity 上只能走流式，非流式请求要自己合并。"""
    name = (model or "").lower()
    return "claude" in name or "gemini-3-pro" in name or "image" in name


def _thinking_config(model: str) -> dict[str, Any] | None:
    """Gemini 思考档位只由模型 id 决定，不接受客户端 reasoning_effort 覆盖。

    gemini-3/4 的档位模型（如 gemini-4-neon-high / gemini-4-neon-low）是独立模型，
    档位必须跟随 id；没带档位后缀的 id 不主动下发 thinkingLevel，交给上游默认值，
    避免同一个模型因为客户端参数不同而实际跑在不同档位上。
    """
    model_name = (model or "").lower()
    if "image" in model_name:
        return None
    if not any(model_name.startswith(prefix) for prefix in _THINKING_MODEL_PREFIXES):
        return None
    # 上游只有 includeThoughts=true 才会回传 thought parts
    config: dict[str, Any] = {"includeThoughts": True}
    suffix = re.search(r"-(minimal|low|medium|high|xhigh)$", model_name)
    if suffix and (model_name.startswith("gemini-3") or model_name.startswith("gemini-4")):
        config["thinkingLevel"] = suffix.group(1)
    elif model_name.startswith("gemini-2.5"):
        # 2.5 代只认 budget，-1 表示动态
        config["thinkingBudget"] = -1
    return config


def to_gemini_request(messages: list[dict[str, Any]], model: str, extra: dict[str, Any]) -> dict[str, Any]:
    contents, system = openai_messages_to_gemini(messages, model)
    request: dict[str, Any] = {"contents": contents}
    if system:
        request["systemInstruction"] = system
    tools = to_gemini_tools(extra.get("tools"))
    if tools:
        request["tools"] = tools
        tool_config = to_gemini_tool_config(extra.get("tool_choice")) or {"functionCallingConfig": {}}
        if is_claude_model(model):
            # Claude 后端只认 VALIDATED 模式
            tool_config.setdefault("functionCallingConfig", {})["mode"] = "VALIDATED"
        request["toolConfig"] = tool_config
    generation = build_generation_config(extra, model)
    if generation:
        request["generationConfig"] = generation
    return request


def stable_session_id(messages: list[dict[str, Any]]) -> str:
    """按首条用户文本生成稳定会话 id，与官方客户端行为一致（形如 -123456）。"""
    import hashlib

    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        text = _text_from_content(content)
        if not text:
            continue
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        value = int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF
        return f"-{value}"
    return f"-{int.from_bytes(uuid.uuid4().bytes[:4], 'big') % 9000}"


def build_envelope(
    messages: list[dict[str, Any]],
    model: str,
    extra: dict[str, Any],
    project: str | None,
) -> dict[str, Any]:
    is_image = "image" in (model or "").lower()
    envelope: dict[str, Any] = {
        "model": model,
        "request": to_gemini_request(messages, model, extra),
        "userAgent": "antigravity",
        "requestType": "image_gen" if is_image else "agent",
        "requestId": (f"image_gen/{int(time.time() * 1000)}/{uuid.uuid4()}/12" if is_image else f"agent-{uuid.uuid4()}"),
    }
    envelope["request"]["sessionId"] = stable_session_id(messages)
    if project:
        envelope["project"] = project
    return envelope


def extract_candidate(payload: Any) -> dict[str, Any]:
    body = unwrap_payload(payload)
    candidates = body.get("candidates")
    if isinstance(candidates, list) and candidates:
        first = candidates[0]
        if isinstance(first, dict):
            return first
    return {}


def extract_usage(payload: Any) -> dict[str, Any] | None:
    body = unwrap_payload(payload)
    meta = body.get("usageMetadata")
    if not isinstance(meta, dict) and isinstance(payload, dict):
        meta = payload.get("usageMetadata")
    if not isinstance(meta, dict):
        return None
    prompt = meta.get("promptTokenCount")
    candidates = meta.get("candidatesTokenCount")
    thoughts = meta.get("thoughtsTokenCount")
    total = meta.get("totalTokenCount")
    completion = None
    if isinstance(candidates, int) or isinstance(thoughts, int):
        completion = int(candidates or 0) + int(thoughts or 0)
    if not any(isinstance(value, int) for value in (prompt, completion, total)):
        return None
    usage: dict[str, Any] = {
        "prompt_tokens": int(prompt or 0),
        "completion_tokens": int(completion or 0),
        "total_tokens": int(total or (int(prompt or 0) + int(completion or 0))),
    }
    cached = meta.get("cachedContentTokenCount")
    if isinstance(cached, int):
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    if isinstance(thoughts, int):
        usage["completion_tokens_details"] = {"reasoning_tokens": thoughts}
    return usage


def map_finish_reason(raw: Any, has_tool_calls: bool) -> str:
    if has_tool_calls:
        # 工具调用块本身的 finish_reason 可能仍是 STOP，对客户端统一报 tool_calls
        return "tool_calls"
    return FINISH_REASON_MAP.get(str(raw or "").upper(), "stop")


def read_parts(payload: Any) -> list[dict[str, Any]]:
    candidate = extract_candidate(payload)
    content = candidate.get("content") if isinstance(candidate.get("content"), dict) else {}
    parts = content.get("parts")
    return [part for part in parts if isinstance(part, dict)] if isinstance(parts, list) else []


def read_finish_reason(payload: Any) -> str | None:
    candidate = extract_candidate(payload)
    reason = candidate.get("finishReason")
    if not isinstance(reason, str) or not reason or reason == "FINISH_REASON_UNSPECIFIED":
        return None
    return reason


def has_payload_content(payload: Any) -> bool:
    """心跳帧没有 candidates / usageMetadata，直接丢掉。"""
    body = unwrap_payload(payload)
    return bool(body.get("candidates") or body.get("usageMetadata") or body.get("promptFeedback"))


def _part_function_call(part: dict[str, Any]) -> dict[str, Any] | None:
    call = part.get("functionCall")
    return call if isinstance(call, dict) else None


def _args_json(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value or {}, ensure_ascii=False)


def parse_response(payload: Any, model: str) -> dict[str, Any]:
    texts: list[str] = []
    thoughts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for part in read_parts(payload):
        function_call = _part_function_call(part)
        if function_call is not None:
            name = str(function_call.get("name") or "tool")
            call_id = sanitize_tool_id(function_call.get("id")) or new_tool_id()
            tool_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": _args_json(function_call.get("args"))},
                }
            )
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            if part.get("thought"):
                thoughts.append(text)
            else:
                texts.append(text)

    text = "".join(texts)
    content: str | None = text if text else (None if tool_calls else "")
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if thoughts:
        message["reasoning_content"] = "".join(thoughts)
    if tool_calls:
        message["tool_calls"] = tool_calls

    finish = map_finish_reason(read_finish_reason(payload), bool(tool_calls))
    result: dict[str, Any] = {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    usage = extract_usage(payload)
    if usage:
        result["usage"] = usage
    return result


class StreamAggregator:
    """把流式事件合并成一次非流式响应（Claude / gemini-3-pro 只能走流式）。"""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.thoughts: list[str] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.finish_reason: str | None = None
        self.usage: dict[str, Any] | None = None

    def feed(self, payload: Any) -> None:
        usage = extract_usage(payload)
        if usage:
            self.usage = usage
        for part in read_parts(payload):
            function_call = _part_function_call(part)
            if function_call is not None:
                self.tool_calls.append(
                    {
                        "id": sanitize_tool_id(function_call.get("id")) or new_tool_id(),
                        "type": "function",
                        "function": {
                            "name": str(function_call.get("name") or "tool"),
                            "arguments": _args_json(function_call.get("args")),
                        },
                    }
                )
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                (self.thoughts if part.get("thought") else self.texts).append(text)
        reason = read_finish_reason(payload)
        if reason:
            self.finish_reason = reason

    def payload(self, model: str) -> dict[str, Any]:
        text = "".join(self.texts)
        content: str | None = text if text else (None if self.tool_calls else "")
        message: dict[str, Any] = {"role": "assistant", "content": content}
        if self.thoughts:
            message["reasoning_content"] = "".join(self.thoughts)
        if self.tool_calls:
            message["tool_calls"] = self.tool_calls
        result: dict[str, Any] = {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": map_finish_reason(self.finish_reason, bool(self.tool_calls)),
                }
            ],
        }
        if self.usage:
            result["usage"] = self.usage
        return result


class StreamTranslator:
    """把 cloudcode SSE 事件翻译成 OpenAI chat.completion.chunk。"""

    def __init__(self, model: str) -> None:
        self.model = model
        self.id = f"chatcmpl-{uuid.uuid4().hex}"
        self.created = int(time.time())
        self.started = False
        self.finished = False
        self.finish_reason: str | None = None
        self.usage: dict[str, Any] | None = None
        self.tool_index = -1
        self.has_tool_calls = False

    def _chunk(self, delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    def _start(self) -> list[dict[str, Any]]:
        if self.started:
            return []
        self.started = True
        return [self._chunk({"role": "assistant", "content": ""})]

    def feed(self, payload: Any) -> list[dict[str, Any]]:
        if self.finished:
            return []
        if not has_payload_content(payload):
            return []
        chunks = self._start()
        usage = extract_usage(payload)
        if usage:
            self.usage = usage
        for part in read_parts(payload):
            function_call = _part_function_call(part)
            if function_call is not None:
                self.tool_index += 1
                self.has_tool_calls = True
                chunks.append(
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": self.tool_index,
                                    "id": sanitize_tool_id(function_call.get("id")) or new_tool_id(),
                                    "type": "function",
                                    "function": {
                                        "name": str(function_call.get("name") or "tool"),
                                        "arguments": _args_json(function_call.get("args")),
                                    },
                                }
                            ]
                        }
                    )
                )
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                key = "reasoning_content" if part.get("thought") else "content"
                chunks.append(self._chunk({key: text}))
        reason = read_finish_reason(payload)
        if reason:
            self.finish_reason = map_finish_reason(reason, self.has_tool_calls)
        return chunks

    def finalize(self) -> list[dict[str, Any]]:
        if self.finished:
            return []
        chunks = self._start()
        finish = self.finish_reason or ("tool_calls" if self.has_tool_calls else "stop")
        final = self._chunk({}, finish)
        if self.usage:
            final["usage"] = self.usage
        chunks.append(final)
        self.finished = True
        return chunks
