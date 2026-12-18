"""后台助手运行管理器：解耦 Agent 执行生命周期与浏览器 SSE 连接。

解决「页面刷新/关闭再进入无法恢复现场」的问题：
1. 发送消息或批准审批时，Agent 在后台 asyncio.Task 中执行，不因浏览器断连而中止；
2. 每次运行维护有序事件缓冲 `(seq, event, data)`，供前端刷新后通过
   `GET /conversations/{id}/stream?after_seq=N` 无缝回放并继续接收实时流；
3. 只有用户显式点击「停止」调用 `cancel_run()` 才会真正中止后台运行；
4. 运行结束后保留短期快照（用于竞态重连），随后自动清理。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

EventTuple = tuple[str, dict[str, Any]]
RunFactory = Callable[[asyncio.Event], AsyncIterator[EventTuple]]

FINISHED_TTL_SECONDS = 300.0
MAX_BUFFERED_EVENTS = 4000


@dataclass
class ActiveRun:
    run_id: str
    conversation_id: str
    admin_id: int
    started_at: float
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    status: str = "running"  # running | done | error | cancelled
    stage: str = "thinking"
    events: list[tuple[int, str, dict[str, Any]]] = field(default_factory=list)
    subscribers: set[asyncio.Queue[tuple[int, str, dict[str, Any]] | None]] = field(default_factory=set)
    task: asyncio.Task[None] | None = None
    finished_at: float | None = None
    _seq: int = 0

    def push(self, event: str, data: dict[str, Any]) -> None:
        self._seq += 1
        seq = self._seq
        if event == "status":
            stage = str(data.get("stage") or "")
            if stage:
                self.stage = stage
        elif event == "approval_required":
            self.stage = "approval"
        if len(self.events) < MAX_BUFFERED_EVENTS:
            self.events.append((seq, event, data))
        for queue in list(self.subscribers):
            with suppress(asyncio.QueueFull):
                queue.put_nowait((seq, event, data))

    def finish(self, status: str) -> None:
        self.status = status
        self.finished_at = time.monotonic()
        for queue in list(self.subscribers):
            with suppress(asyncio.QueueFull):
                queue.put_nowait(None)

    def info(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "stage": self.stage,
            "last_seq": self._seq,
            "started_at": self.started_at,
        }


class AssistantRunManager:
    def __init__(self) -> None:
        self._runs: dict[str, ActiveRun] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        stale = [
            conv_id
            for conv_id, run in self._runs.items()
            if run.status != "running"
            and run.finished_at is not None
            and (now - run.finished_at) > FINISHED_TTL_SECONDS
            and not run.subscribers
        ]
        for conv_id in stale:
            self._runs.pop(conv_id, None)

    def get_run(self, conversation_id: str, admin_id: int) -> ActiveRun | None:
        self._prune()
        run = self._runs.get(conversation_id)
        if run is None or run.admin_id != admin_id:
            return None
        return run

    def active_info(self, conversation_id: str, admin_id: int) -> dict[str, Any] | None:
        run = self.get_run(conversation_id, admin_id)
        if run is None or run.status != "running":
            return None
        return run.info()

    def is_running(self, conversation_id: str, admin_id: int) -> bool:
        run = self.get_run(conversation_id, admin_id)
        return run is not None and run.status == "running"

    def running_conversation_ids(self, admin_id: int) -> set[str]:
        self._prune()
        return {
            conv_id
            for conv_id, run in self._runs.items()
            if run.admin_id == admin_id and run.status == "running"
        }

    def start_run(
        self,
        *,
        conversation_id: str,
        admin_id: int,
        factory: RunFactory,
        prelude: list[EventTuple] | None = None,
    ) -> ActiveRun:
        self._prune()
        existing = self._runs.get(conversation_id)
        if existing is not None and existing.status == "running":
            raise RuntimeError("该会话正在执行中，请等待完成或先停止")

        run = ActiveRun(
            run_id=uuid.uuid4().hex,
            conversation_id=conversation_id,
            admin_id=admin_id,
            started_at=time.time(),
        )
        for event_name, payload in prelude or []:
            run.push(event_name, payload)
        self._runs[conversation_id] = run

        async def _runner() -> None:
            final_status = "done"
            try:
                async for event_name, payload in factory(run.cancel_event):
                    run.push(event_name, payload)
                    if event_name == "error":
                        final_status = "error"
                if run.cancel_event.is_set():
                    final_status = "cancelled"
            except asyncio.CancelledError:
                final_status = "cancelled"
                run.push("done", {"conversation_id": conversation_id, "cancelled": True, "awaiting_approval": False})
            except Exception as error:  # noqa: BLE001
                final_status = "error"
                run.push("error", {"message": f"后台执行异常：{error}", "code": "internal_error"})
            finally:
                run.finish(final_status)

        run.task = asyncio.create_task(_runner())
        return run

    async def cancel_run(self, conversation_id: str, admin_id: int) -> bool:
        run = self.get_run(conversation_id, admin_id)
        if run is None or run.status != "running":
            return False
        run.cancel_event.set()
        if run.task is not None and not run.task.done():
            run.task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(run.task), timeout=2.0)
        return True

    async def subscribe(
        self,
        run: ActiveRun,
        *,
        after_seq: int = 0,
    ) -> AsyncIterator[tuple[int, str, dict[str, Any]]]:
        queue: asyncio.Queue[tuple[int, str, dict[str, Any]] | None] = asyncio.Queue(maxsize=2048)
        run.subscribers.add(queue)
        last_sent = max(0, int(after_seq or 0))
        try:
            # 先回放缓冲事件
            for seq, event_name, payload in list(run.events):
                if seq > last_sent:
                    last_sent = seq
                    yield seq, event_name, payload
            if run.status != "running":
                return
            while True:
                item = await queue.get()
                if item is None:
                    # 排空可能残留在缓冲中未发出的尾部事件
                    for seq, event_name, payload in list(run.events):
                        if seq > last_sent:
                            last_sent = seq
                            yield seq, event_name, payload
                    return
                seq, event_name, payload = item
                if seq <= last_sent:
                    continue
                last_sent = seq
                yield seq, event_name, payload
        finally:
            run.subscribers.discard(queue)


run_manager = AssistantRunManager()
