"""会话级大结果暂存区：避免超长工具输出被截断后丢失后半段信息。

当工具返回 JSON 超过模型单轮上限时，把完整文本存入带 TTL 的内存缓存并返回 output_id；
模型可调用 `read_output(output_id, offset, limit, grep)` 分页或按关键词检索完整内容。
"""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

MAX_ENTRIES = 256
TTL_SECONDS = 3600
MAX_ENTRY_CHARS = 500_000


@dataclass
class _Entry:
    output_id: str
    admin_id: int
    conversation_id: str
    tool_name: str
    text: str
    created_at: float


class OutputStore:
    def __init__(self) -> None:
        self._items: OrderedDict[str, _Entry] = OrderedDict()

    def _evict(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._items.items() if now - v.created_at > TTL_SECONDS]
        for key in expired:
            self._items.pop(key, None)
        while len(self._items) > MAX_ENTRIES:
            self._items.popitem(last=False)

    def put(
        self,
        *,
        admin_id: int,
        conversation_id: str,
        tool_name: str,
        text: str,
    ) -> str:
        self._evict()
        output_id = "out_" + secrets.token_hex(8)
        bounded = text[:MAX_ENTRY_CHARS]
        self._items[output_id] = _Entry(
            output_id=output_id,
            admin_id=admin_id,
            conversation_id=conversation_id,
            tool_name=tool_name,
            text=bounded,
            created_at=time.monotonic(),
        )
        self._items.move_to_end(output_id)
        return output_id

    def read(
        self,
        *,
        admin_id: int,
        conversation_id: str,
        output_id: str,
        offset: int = 0,
        limit: int = 4000,
        grep: str = "",
    ) -> dict[str, Any] | None:
        self._evict()
        entry = self._items.get(output_id)
        if entry is None:
            return None
        if entry.admin_id != admin_id or (
            conversation_id and entry.conversation_id and entry.conversation_id != conversation_id
        ):
            return None
        self._items.move_to_end(output_id)
        safe_limit = max(200, min(int(limit or 4000), 12000))
        safe_offset = max(0, int(offset or 0))
        keyword = (grep or "").strip()
        if keyword:
            lines = entry.text.splitlines()
            lowered = keyword.lower()
            matches: list[dict[str, Any]] = []
            for idx, line in enumerate(lines, start=1):
                lower_line = line.lower()
                pos = lower_line.find(lowered)
                if pos < 0:
                    continue
                if len(line) <= 500:
                    snippet = line
                else:
                    win_start = max(0, pos - 180)
                    win_end = min(len(line), pos + len(lowered) + 320)
                    snippet = (
                        ("…" if win_start > 0 else "")
                        + line[win_start:win_end]
                        + ("…" if win_end < len(line) else "")
                    )
                matches.append({"line": idx, "offset": pos, "text": snippet})
                if len(matches) >= 50:
                    break
            return {
                "output_id": output_id,
                "tool_name": entry.tool_name,
                "total_chars": len(entry.text),
                "total_lines": len(lines),
                "grep": keyword,
                "match_count": len(matches),
                "matches": matches,
            }
        chunk = entry.text[safe_offset : safe_offset + safe_limit]
        next_offset = safe_offset + len(chunk)
        return {
            "output_id": output_id,
            "tool_name": entry.tool_name,
            "total_chars": len(entry.text),
            "offset": safe_offset,
            "returned_chars": len(chunk),
            "has_more": next_offset < len(entry.text),
            "next_offset": next_offset if next_offset < len(entry.text) else None,
            "content": chunk,
        }


output_store = OutputStore()
