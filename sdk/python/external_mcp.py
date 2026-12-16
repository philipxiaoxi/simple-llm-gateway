"""Minimal outbound external-MCP worker SDK (Python 3.11+, httpx)."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import random
import tempfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)


class InputFile(NamedTuple):
    field: str
    file_id: str
    filename: str
    content_type: str
    size_bytes: int
    download_path: str
    expires_at: str


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(256 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


class Worker:
    def __init__(self, platform_url: str, credential: str, *, version: str = "1.0.0", description: str = ""):
        url = urlsplit(platform_url)
        if not url.hostname or url.username or url.password or url.query or url.fragment or (
            url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
        ):
            raise ValueError("Use an HTTPS platform URL (HTTP is allowed only for local development)")
        self.url = platform_url.rstrip("/") + "/v1/external-mcp"
        self.credential = credential
        self.instance_id = str(uuid.uuid4())
        self.version, self.description = version, description
        self.tools: dict[str, tuple[dict, Any]] = {}
        self.lease: dict = {}
        self._call_context: ContextVar = ContextVar("external_mcp_call", default=None)

    def tool(self, name: str, description: str, input_schema: dict, **metadata: Any):
        def register(handler):
            if name in self.tools:
                raise ValueError(f"Duplicate tool: {name}")
            self.tools[name] = ({**metadata, "name": name, "description": description, "input_schema": input_schema}, handler)
            return handler
        return register

    async def _request(self, client, method, path, *, registration=False, **kwargs):
        token = self.credential if registration else self.lease["lease_token"]
        headers = {"Authorization": "Bearer " + token}
        for attempt in range(2):
            try:
                response = await client.request(method, self.url + path, headers=headers, **kwargs)
                response.raise_for_status()
                return response.json() if response.status_code != 204 else None
            except httpx.RemoteProtocolError:
                # Reverse proxies often close idle HTTP/1.1 keep-alive connections; retry once on a fresh socket.
                if attempt:
                    raise

    def _require_context(self) -> tuple[Any, str, dict, list[str], list[InputFile], list[tempfile.TemporaryDirectory]]:
        context = self._call_context.get()
        if context is None:
            raise RuntimeError("Call this helper inside an active tool handler")
        return context

    def input_files(self, field: str | None = None) -> list[InputFile]:
        """Return binary input files attached to the current tool call, optionally filtered by field."""
        _, _, _, _, inputs, _ = self._require_context()
        if field is None:
            return list(inputs)
        return [item for item in inputs if item.field == field]

    def input_file(self, field: str) -> InputFile | None:
        """Return the first binary input file for `field`, or None if not provided."""
        matches = self.input_files(field)
        return matches[0] if matches else None

    def _resolve_input(self, file_or_id: InputFile | str) -> InputFile:
        _, _, _, _, inputs, _ = self._require_context()
        if isinstance(file_or_id, InputFile):
            return file_or_id
        for item in inputs:
            if item.file_id == file_or_id:
                return item
        raise KeyError(f"Input file not found in current call: {file_or_id}")

    @asynccontextmanager
    async def stream_input(self, file_or_id: InputFile | str) -> AsyncIterator[httpx.Response]:
        """Stream an input file from the gateway without buffering it in memory."""
        client, _, call, _, _, _ = self._require_context()
        item = self._resolve_input(file_or_id)
        headers = {
            "Authorization": "Bearer " + self.lease["lease_token"],
            "X-Dispatch-Id": call["dispatch_id"],
        }
        async with client.stream("GET", self.url + item.download_path, headers=headers, timeout=None) as response:
            response.raise_for_status()
            yield response

    async def download_input(self, file_or_id: InputFile | str, dest: str | Path | None = None) -> Path:
        """Stream an input file to disk.

        When `dest` is omitted, a temporary file is created and automatically deleted after the tool returns.
        Pass an explicit `dest` path if you need the file to persist for an async background job.
        """
        _, _, _, _, _, temp_dirs = self._require_context()
        item = self._resolve_input(file_or_id)
        if dest is None:
            temp_dir = tempfile.TemporaryDirectory(prefix="ext_mcp_in_")
            temp_dirs.append(temp_dir)
            safe_name = Path(item.filename).name or f"{item.file_id}.bin"
            target = Path(temp_dir.name) / safe_name
        else:
            target = Path(dest)
            target.parent.mkdir(parents=True, exist_ok=True)
        async with self.stream_input(item) as response:
            with target.open("wb") as stream:
                async for chunk in response.aiter_bytes(64 * 1024):
                    if chunk:
                        await asyncio.to_thread(stream.write, chunk)
        return target

    async def read_input_bytes(self, file_or_id: InputFile | str) -> bytes:
        """Read an input file into memory as bytes (suitable for small/medium files)."""
        buf = bytearray()
        async with self.stream_input(file_or_id) as response:
            async for chunk in response.aiter_bytes(64 * 1024):
                buf.extend(chunk)
        return bytes(buf)

    async def report_progress(self, progress: float, *, total: float | None = None, message: str = "") -> None:
        """Report best-effort progress for the current tool call (forwarded to MCP notifications/progress)."""
        client, root, call, _, _, _ = self._require_context()
        payload: dict[str, Any] = {"dispatch_id": call["dispatch_id"], "progress": float(progress)}
        if total is not None:
            payload["total"] = float(total)
        if message:
            payload["message"] = str(message)[:500]
        # Progress updates are best-effort and must never abort an in-flight tool execution.
        with suppress(httpx.HTTPError, TimeoutError):
            await self._request(client, "POST", root + f"/calls/{call['call_id']}/progress", json=payload)

    async def _reserve_artifact(self, client, root, call, *, filename: str, content_type: str, size: int, sha256: str) -> dict:
        path = root + f"/calls/{call['call_id']}/artifacts"
        payload = {
            "dispatch_id": call["dispatch_id"],
            "filename": filename,
            "content_type": content_type,
            "size_bytes": size,
            "sha256": sha256,
        }
        try:
            return await self._request(client, "POST", path, json=payload)
        except httpx.HTTPStatusError as exc:
            # Backwards compatibility with older gateways that do not accept `sha256`.
            if exc.response.status_code == 422:
                payload.pop("sha256", None)
                return await self._request(client, "POST", path, json=payload)
            raise

    async def upload_file(self, path: str | Path, *, filename: str | None = None,
                          content_type: str = "application/octet-stream") -> str:
        """Upload a local file and attach it to the current successful tool result (deduplicated by sha256)."""
        client, root, call, artifacts, _, _ = self._require_context()
        source = Path(path)
        size = source.stat().st_size
        sha256 = await asyncio.to_thread(_file_sha256, source)
        slot = await self._reserve_artifact(
            client, root, call, filename=filename or source.name, content_type=content_type, size=size, sha256=sha256
        )
        if not slot.get("reused"):
            for attempt in range(2):
                try:
                    with source.open("rb") as stream:
                        async def chunks(s=stream):
                            while chunk := await asyncio.to_thread(s.read, 64 * 1024):
                                yield chunk

                        response = await client.put(slot["upload_url"], content=chunks(), timeout=None, headers={
                            "Authorization": "Bearer " + slot["upload_token"], "Content-Length": str(size),
                            "Content-Type": "application/octet-stream",
                        })
                        response.raise_for_status()
                    break
                except httpx.RemoteProtocolError:
                    if attempt:
                        raise
        artifacts.append(slot["artifact_id"])
        return slot["artifact_id"]

    async def upload_bytes(self, data: bytes | bytearray | memoryview, *, filename: str,
                           content_type: str = "application/octet-stream") -> str:
        """Upload raw bytes and attach them to the current successful tool result (deduplicated by sha256)."""
        client, root, call, artifacts, _, _ = self._require_context()
        raw = bytes(data)
        sha256 = hashlib.sha256(raw).hexdigest()
        slot = await self._reserve_artifact(
            client, root, call, filename=filename, content_type=content_type, size=len(raw), sha256=sha256
        )
        if not slot.get("reused"):
            for attempt in range(2):
                try:
                    response = await client.put(slot["upload_url"], content=raw, timeout=None, headers={
                        "Authorization": "Bearer " + slot["upload_token"], "Content-Length": str(len(raw)),
                        "Content-Type": "application/octet-stream",
                    })
                    response.raise_for_status()
                    break
                except httpx.RemoteProtocolError:
                    if attempt:
                        raise
        artifacts.append(slot["artifact_id"])
        return slot["artifact_id"]

    async def _heartbeat(self, client, root):
        failures = 0
        while True:
            await asyncio.sleep(self.lease["heartbeat_seconds"])
            try:
                self.lease = await self._request(client, "PUT", root + "/lease")
                failures = 0
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {401, 410} or exc.response.status_code < 500:
                    raise
                failures += 1
                if failures >= 3:
                    raise
                logger.warning("Heartbeat transient HTTP %s (%s/3); retrying without cancelling active work", exc.response.status_code, failures)
                await asyncio.sleep(min(4.0, float(failures)))
            except httpx.TransportError as exc:
                failures += 1
                if failures >= 3:
                    raise
                logger.warning("Heartbeat transient transport error (%s/3): %s; retrying", failures, type(exc).__name__)
                await asyncio.sleep(min(4.0, float(failures)))

    async def _work(self, client, root):
        claim_failures = 0
        while True:
            try:
                call = await self._request(client, "POST", root + "/claims")
                claim_failures = 0
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {401, 410} or exc.response.status_code < 500:
                    raise
                claim_failures += 1
                if claim_failures >= 3:
                    raise
                logger.warning("Claim transient HTTP %s (%s/3); retrying", exc.response.status_code, claim_failures)
                await asyncio.sleep(min(2.0, 0.5 * claim_failures))
                continue
            except httpx.TransportError as exc:
                claim_failures += 1
                if claim_failures >= 3:
                    raise
                logger.warning("Claim transient transport error (%s/3): %s; retrying", claim_failures, type(exc).__name__)
                await asyncio.sleep(min(2.0, 0.5 * claim_failures))
                continue
            if call is None:
                continue
            report: dict = {"dispatch_id": call["dispatch_id"]}
            temp_dirs: list[tempfile.TemporaryDirectory] = []
            try:
                remaining = (datetime.fromisoformat(call["deadline_at"]) - datetime.now(UTC)).total_seconds()
                if remaining <= 0:
                    raise TimeoutError
                inputs = [
                    InputFile(
                        field=item["field"],
                        file_id=item["file_id"],
                        filename=item["filename"],
                        content_type=item["content_type"],
                        size_bytes=item["size_bytes"],
                        download_path=item["download_path"],
                        expires_at=item["expires_at"],
                    )
                    for item in call.get("inputs") or []
                ]
                async with asyncio.timeout(remaining):
                    handler = self.tools[call["operation"]][1]
                    artifacts: list[str] = []
                    token = self._call_context.set((client, root, call, artifacts, inputs, temp_dirs))
                    try:
                        if inspect.iscoroutinefunction(handler):
                            value = await handler(**call["arguments"])
                        else:
                            value = await asyncio.to_thread(handler, **call["arguments"])
                    finally:
                        self._call_context.reset(token)
                    if not isinstance(value, dict):
                        raise TypeError("Tool must return a JSON object")
                    report.update(ok=True, result=value)
                    if artifacts:
                        report["artifact_ids"] = artifacts
            except TimeoutError:
                report.update(ok=False, error={"type": "timeout"})
            except Exception:
                report.update(ok=False, error={"type": "external_error"})
            finally:
                for temp_dir in temp_dirs:
                    temp_dir.cleanup()
            path = root + f"/calls/{call['call_id']}/result"
            for attempt in range(3):
                try:
                    await self._request(client, "PUT", path, json=report)
                    break
                except httpx.TransportError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.5 * (attempt + 1))
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 410 and exc.response.json().get("detail", {}).get("error", {}).get("type") == "call_finished":
                        break
                    if exc.response.status_code >= 500 and attempt < 2:
                        await asyncio.sleep(0.5 * (attempt + 1))
                        continue
                    raise

    async def run(self):
        root = f"/instances/{self.instance_id}"
        manifest = {"protocol_version": "external-mcp/v1", "instance_id": self.instance_id,
                    "version": self.version, "description": self.description,
                    "tools": [definition for definition, _ in self.tools.values()]}
        delay = 1.0
        limits = httpx.Limits(keepalive_expiry=4.0, max_connections=20, max_keepalive_connections=10)
        async with httpx.AsyncClient(timeout=25, follow_redirects=False, limits=limits) as client:
            try:
                while True:
                    tasks = []
                    try:
                        self.lease = await self._request(client, "POST", "/instances", registration=True, json=manifest)
                        delay = 1.0
                        tasks = [asyncio.create_task(self._heartbeat(client, root)), asyncio.create_task(self._work(client, root))]
                        await asyncio.gather(*tasks)
                    except httpx.HTTPStatusError as exc:
                        code = exc.response.status_code
                        if code in {400, 401, 403, 404, 422} and not tasks:
                            raise
                        logger.warning("External MCP connection interrupted (HTTP %s); retrying", code)
                    except httpx.TransportError:
                        logger.warning("External MCP transport interrupted; retrying")
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                    await asyncio.sleep(delay + random.random())
                    delay = min(20, delay * 2)
            finally:
                if self.lease:
                    try:
                        async with asyncio.timeout(3):
                            await self._request(client, "DELETE", root + "/lease")
                    except (httpx.HTTPError, TimeoutError):
                        pass
