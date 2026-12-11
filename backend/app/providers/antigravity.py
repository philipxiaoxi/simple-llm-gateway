"""Antigravity（Google AI Pro / Ultra）供应商。

上游是 Google 内部的 cloudcode-pa 接口，协议与 Gemini 原生 API 接近但不兼容。
实现细节对齐 AIClient2API 的实测结论（UA、信封字段、工具 id、占位签名、
非流式改流式合并、5h/周额度窗口），仅供自用账号接入。
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from sqlalchemy.orm import object_session

from app.clock import utcnow
from app.config import get_settings
from app.crypto import decrypt_secret
from app.models import UpstreamAccount
from app.providers.antigravity_protocol import (
    StreamAggregator,
    StreamTranslator,
    build_envelope,
    parse_response,
    requires_stream_for_non_stream,
)
from app.providers.base import Provider, QuotaItem, QuotaView
from app.services import gemini_oauth
from app.services.model_caps import (
    dump_model_records,
    enrich_model_records,
    load_catalog_index,
    serialize_record,
)
from app.services.upstream_error import pick_headers

STREAM_READ_TIMEOUT_SECONDS = 300
CONNECT_TIMEOUT_SECONDS = 10


class AntigravityError(Exception):
    """带 HTTP 状态和结构化详情的供应商错误，便于网关按上游语义归类与审计。"""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response = None
        # 交给网关写入 request_logs.error_detail：端点、rpc 状态、原始报文、重试记录
        self.detail: dict[str, Any] = detail or {}


def _rpc_error(payload: Any) -> dict[str, Any] | None:
    body = payload if isinstance(payload, dict) else {}
    error = body.get("error")
    if not isinstance(error, dict):
        inner = body.get("response")
        error = inner.get("error") if isinstance(inner, dict) else None
    return error if isinstance(error, dict) else None


def _attempt_detail(endpoint: str, status_code: int | None = None, error: str | None = None) -> dict[str, Any]:
    attempt: dict[str, Any] = {"endpoint": endpoint}
    if status_code is not None:
        attempt["status"] = status_code
    if error:
        attempt["error"] = error[:300]
    return attempt


def error_from_payload(
    status_code: int,
    text: str,
    *,
    endpoint: str | None = None,
    response_headers: dict[str, str] | None = None,
) -> AntigravityError:
    payload: Any = None
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    detail: dict[str, Any] = {"upstream_status": status_code}
    if endpoint:
        detail["endpoint"] = endpoint
    if response_headers:
        detail["response_headers"] = response_headers
    rpc = _rpc_error(payload)
    if rpc is not None:
        for source, target in (("code", "rpc_code"), ("status", "rpc_status"), ("message", "rpc_message")):
            value = rpc.get(source)
            if value is not None and value != "":
                detail[target] = value
        details = rpc.get("details")
        if details:
            detail["rpc_details"] = json.dumps(details, ensure_ascii=False)[:4000]
        http_status, message, reset_at = gemini_oauth.upstream_error(payload)
        if reset_at:
            detail["quota_reset"] = reset_at
        detail["response_body"] = text[:4000]
        if gemini_oauth.is_tos_violation(payload):
            detail["tos_violation"] = True
            return AntigravityError(
                f"Google 判定该账号违反使用条款，已停止服务：{message}", 403, detail=detail
            )
        if reset_at:
            message = f"{message}（额度恢复时间：{reset_at}）"
        return AntigravityError(message, http_status, detail=detail)
    message = text.strip()[:500] or f"上游返回 {status_code}"
    if text.strip():
        detail["response_body"] = text[:4000]
    if status_code == 401:
        return AntigravityError(f"Google 授权失效，请重新授权：{message}", 401, detail=detail)
    return AntigravityError(message, status_code, detail=detail)


async def access_token(account: UpstreamAccount) -> str:
    """取可用的 access token：能拿到会话就顺手刷新。"""
    settings = get_settings()
    session = object_session(account)
    if session is not None and account.source != "agent":
        try:
            return await gemini_oauth.refresh_if_needed(session, account)
        except ValueError:
            pass
    if account.oauth_token is not None:
        return decrypt_secret(account.oauth_token.access_token_encrypted, settings.app_secret_key)
    raise ValueError("Antigravity 账号尚未授权")


class AntigravityProvider(Provider):
    id = "antigravity"
    label = "Antigravity（Google AI Pro）"
    auth_type = "oauth"
    default_base_url = "https://daily-cloudcode-pa.googleapis.com"
    default_models: list[str] = []
    responses_via_chat = True

    def missing_credential(self, account: UpstreamAccount) -> bool:
        return account.oauth_token is None and not account.api_key_encrypted

    async def prepare_credential(self, account: UpstreamAccount, db: Any) -> str:
        if account.source == "agent":
            return "agent-managed"
        return await gemini_oauth.refresh_if_needed(db, account)

    def outbound_headers(self, account: UpstreamAccount, token: str, model: str | None = None) -> dict[str, str]:
        return gemini_oauth.cli_headers(token)

    async def _project(self, account: UpstreamAccount, token: str, bases: list[str]) -> str | None:
        cached = gemini_oauth.cached_project(account.id)
        if cached:
            return cached
        last_error: Exception | None = None
        for base in bases:
            try:
                return await gemini_oauth.resolve_project(account, token, base)
            except Exception as error:
                last_error = error
        if last_error is not None:
            raise last_error
        return None

    # ---- HTTP ----

    @staticmethod
    def _timeout(stream: bool) -> httpx.Timeout:
        settings = get_settings()
        read = max(STREAM_READ_TIMEOUT_SECONDS, settings.request_timeout_seconds) if stream else settings.request_timeout_seconds
        return httpx.Timeout(read, connect=CONNECT_TIMEOUT_SECONDS, write=settings.request_timeout_seconds)

    async def _post(self, bases: list[str], path: str, body: dict[str, Any], token: str) -> dict[str, Any]:
        last_error: Exception | None = None
        attempts: list[dict[str, Any]] = []
        for base in bases:
            url = gemini_oauth.endpoint(base, path)
            try:
                async with httpx.AsyncClient(timeout=self._timeout(False)) as client:
                    response = await client.post(
                        url,
                        headers=gemini_oauth.cli_headers(token),
                        json=body,
                    )
            except httpx.HTTPError as error:
                last_error = error
                attempts.append(_attempt_detail(url, error=f"{type(error).__name__}: {error}"))
                continue
            if response.status_code >= 400:
                error = error_from_payload(
                    response.status_code,
                    response.text,
                    endpoint=url,
                    response_headers=pick_headers(response.headers),
                )
                # 请求/凭据/额度问题换端点也没用，直接失败；其余换下一个端点
                if response.status_code in (400, 401, 403, 429):
                    error.detail["attempts"] = [*attempts, _attempt_detail(url, response.status_code)]
                    error.detail["endpoints_tried"] = bases[: bases.index(base) + 1]
                    raise error
                last_error = error
                attempts.append(_attempt_detail(url, response.status_code, str(error)))
                continue
            try:
                payload = response.json()
            except ValueError as error:
                last_error = AntigravityError(
                    f"上游返回的不是 JSON：{response.text[:300]}",
                    response.status_code,
                    detail={
                        "endpoint": url,
                        "upstream_status": response.status_code,
                        "response_body": response.text[:4000],
                        "attempts": attempts,
                    },
                )
                raise last_error from error
            if not isinstance(payload, dict):
                raise AntigravityError(
                    "上游响应结构无法识别",
                    response.status_code,
                    detail={
                        "endpoint": url,
                        "upstream_status": response.status_code,
                        "response_body": response.text[:4000],
                    },
                )
            return payload
        detail: dict[str, Any] = {"attempts": attempts, "endpoints_tried": bases}
        last_detail = getattr(last_error, "detail", None)
        if isinstance(last_detail, dict):
            detail.update({key: value for key, value in last_detail.items() if key not in detail})
        raise AntigravityError(f"上游不可达：{last_error}", 502, detail=detail)

    async def _open_stream(
        self,
        bases: list[str],
        payload: dict[str, Any],
        token: str,
    ) -> tuple[httpx.AsyncClient, httpx.Response]:
        last_error: Exception | None = None
        attempts: list[dict[str, Any]] = []
        for base in bases:
            client = httpx.AsyncClient(timeout=self._timeout(True))
            url = gemini_oauth.endpoint(base, "/v1internal:streamGenerateContent?alt=sse")
            request = client.build_request(
                "POST",
                url,
                headers={**gemini_oauth.cli_headers(token), "Accept": "text/event-stream"},
                json=payload,
            )
            try:
                response = await client.send(request, stream=True)
            except httpx.HTTPError as error:
                await client.aclose()
                last_error = error
                attempts.append(_attempt_detail(url, error=f"{type(error).__name__}: {error}"))
                continue
            if response.status_code < 400:
                return client, response
            text = (await response.aread()).decode("utf-8", "replace")
            headers = pick_headers(response.headers)
            await response.aclose()
            await client.aclose()
            error = error_from_payload(
                response.status_code,
                text,
                endpoint=url,
                response_headers=headers,
            )
            error.detail["attempts"] = [*attempts, _attempt_detail(url, response.status_code)]
            error.detail["endpoints_tried"] = bases[: bases.index(base) + 1]
            if response.status_code in (400, 401, 403, 429):
                raise error
            last_error = error
            attempts.append(_attempt_detail(url, response.status_code, str(error)))
        detail: dict[str, Any] = {"attempts": attempts, "endpoints_tried": bases}
        last_detail = getattr(last_error, "detail", None)
        if isinstance(last_detail, dict):
            detail.update({key: value for key, value in last_detail.items() if key not in detail})
        raise AntigravityError(f"上游不可达：{last_error}", 502, detail=detail)

    # ---- 请求 ----

    def _envelope(
        self,
        messages: list[dict[str, Any]],
        model: str,
        extra: dict[str, Any],
        project: str | None,
    ) -> dict[str, Any]:
        return build_envelope(messages, model, extra, project)

    async def _events(
        self,
        bases: list[str],
        payload: dict[str, Any],
        token: str,
    ) -> AsyncIterator[dict[str, Any]]:
        """打开 SSE 并逐条产出 cloudcode 事件（已做错误/拦截判定）。"""
        client, response = await self._open_stream(bases, payload, token)

        async def generator() -> AsyncIterator[dict[str, Any]]:
            try:
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        event = json.loads(data)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if isinstance(event.get("error"), dict):
                        error = error_from_payload(
                            400,
                            json.dumps(event, ensure_ascii=False),
                            endpoint=str(response.request.url),
                        )
                        error.detail.setdefault("model", payload.get("model"))
                        raise error
                    block = gemini_oauth.prompt_block_reason(event)
                    if block:
                        raise AntigravityError(f"上游拦截了本次请求：{block}", 400)
                    yield event
            finally:
                await response.aclose()
                await client.aclose()

        return generator()

    async def _once(
        self,
        bases: list[str],
        payload: dict[str, Any],
        model: str,
        token: str,
    ) -> dict[str, Any]:
        # claude / gemini-3-pro 在 Antigravity 上只能走流式，非流式请求自己合并
        if requires_stream_for_non_stream(model):
            aggregator = StreamAggregator()
            async for event in await self._events(bases, payload, token):
                aggregator.feed(event)
            return aggregator.payload(model)
        raw = await self._post(bases, "/v1internal:generateContent", payload, token)
        return parse_response(raw, model)

    async def _stream(
        self,
        bases: list[str],
        payload: dict[str, Any],
        model: str,
        token: str,
    ) -> AsyncIterator[dict[str, Any]]:
        events = await self._events(bases, payload, token)

        async def generator() -> AsyncIterator[dict[str, Any]]:
            translator = StreamTranslator(model)
            async for event in events:
                for chunk in translator.feed(event):
                    yield chunk
            for chunk in translator.finalize():
                yield chunk

        return generator()

    async def complete(
        self,
        account: UpstreamAccount,
        messages: list[dict[str, Any]],
        model: str,
        stream: bool,
        extra: dict[str, Any],
        api_key: str,
    ) -> Any:
        token = api_key or "agent-managed"
        bases = gemini_oauth.candidate_bases(account)
        project = await self._project(account, token, bases)
        try:
            payload = self._envelope(messages, model, extra, project)
        except ValueError as error:
            # 客户端请求结构问题（如未完成的工具调用）按 400 透传，不记成上游故障
            raise AntigravityError(str(error), 400) from error
        try:
            if stream:
                return await self._stream(bases, payload, model, token)
            return await self._once(bases, payload, model, token)
        except AntigravityError as error:
            # 补齐排查上下文：用的是哪个模型、哪个项目、账号配了哪些端点
            error.detail.setdefault("model", model)
            if project:
                error.detail.setdefault("project", project)
            error.detail.setdefault("endpoints_tried", bases)
            raise

    async def post_native(
        self,
        account: UpstreamAccount,
        body: dict[str, Any],
        token: str,
        inbound_headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        raise NotImplementedError("Antigravity 不支持 Anthropic 原生直通")

    # ---- 管理操作 ----

    async def probe(self, account: UpstreamAccount) -> dict[str, Any]:
        started = time.perf_counter()
        token = "agent-managed" if account.source == "agent" else await access_token(account)
        bases = gemini_oauth.candidate_bases(account)
        payload: dict[str, Any] | None = None
        project: str | None = None
        try:
            last_error: Exception | None = None
            for base in bases:
                try:
                    async with httpx.AsyncClient(timeout=self._timeout(False)) as client:
                        payload = await gemini_oauth.load_code_assist(token, base, client=client)
                    project = gemini_oauth.parse_project(payload)
                    break
                except Exception as error:
                    last_error = error
            if payload is None:
                raise last_error or ValueError("loadCodeAssist 失败")
            if not project:
                # 管理端探测允许触发开通长任务，避免用户先去装一次 Antigravity
                gemini_oauth.forget_project(account.id)
                project = await gemini_oauth.resolve_project(account, token, bases[0], allow_onboard=True)
        except Exception as error:
            latency = int((time.perf_counter() - started) * 1000)
            account.last_probe_ok = False
            account.last_probe_latency_ms = latency
            account.last_probe_message = str(error)[:500]
            account.last_probe_at = utcnow()
            return {"ok": False, "latency_ms": latency, "message": account.last_probe_message}
        latency = int((time.perf_counter() - started) * 1000)
        if project:
            gemini_oauth.remember_project(account.id, project)
        tier = gemini_oauth.parse_tier(payload)
        message = f"ok project={project or '-'} tier={tier or '-'}"
        account.last_probe_ok = True
        account.last_probe_latency_ms = latency
        account.last_probe_message = message
        account.last_probe_at = utcnow()
        return {"ok": True, "latency_ms": latency, "message": message}

    async def list_models(self, account: UpstreamAccount) -> dict[str, Any]:
        token = await access_token(account)
        bases = gemini_oauth.candidate_bases(account)
        project = await self._project(account, token, bases)
        last_error: Exception | None = None
        payload: dict[str, Any] | None = None
        for base in bases:
            try:
                payload = await gemini_oauth.fetch_available_models(token, project, base)
                break
            except Exception as error:
                last_error = error
        if payload is None:
            return {"ok": False, "models": [], "message": str(last_error)[:500]}
        entries = gemini_oauth.parse_available_models(payload)
        if not entries:
            return {"ok": False, "models": [], "message": "上游没有返回可用模型"}
        records = enrich_model_records(
            entries,
            account.models_json,
            provider=account.provider,
            catalog=load_catalog_index(),
        )
        account.models_json = dump_model_records(records)
        account.models_updated_at = utcnow()
        return {
            "ok": True,
            "models": [serialize_record(record) for record in records],
            "source": "v1internal:fetchAvailableModels",
        }

    async def load_quota(self, account: UpstreamAccount, token: str) -> QuotaView:
        with contextlib.suppress(ValueError):
            token = await access_token(account) or token
        bases = gemini_oauth.candidate_bases(account)
        try:
            project = await self._project(account, token, bases)
        except Exception as error:
            return QuotaView(ok=False, message=str(error)[:300])
        if not project:
            return QuotaView(ok=False, message="账号还没有分配项目，先在后台点「探测」完成开通")

        windows: list[dict[str, Any]] = []
        last_error: Exception | None = None
        for base in bases:
            try:
                summary = await gemini_oauth.fetch_quota_summary(token, project, base)
                windows = gemini_oauth.parse_quota_windows(summary)
                if windows:
                    break
            except Exception as error:
                last_error = error
        if not windows:
            # 摘要接口不可用时退回模型自带的 quotaInfo
            for base in bases:
                try:
                    payload = await gemini_oauth.fetch_available_models(token, project, base)
                except Exception:
                    continue
                fraction, reset = gemini_oauth.parse_model_quota(payload)
                if fraction is not None:
                    windows = [
                        {
                            "window": "model",
                            "label": "模型额度",
                            "fraction": fraction,
                            "reset": reset,
                        }
                    ]
                    break
        if not windows:
            return QuotaView(ok=False, message=str(last_error)[:300] if last_error else "没有解析到额度")
        items: list[QuotaItem] = []
        for window in windows:
            # 上游给的是 remainingFraction（剩余比例），后台进度条统一按「已用百分比」
            # 渲染（100% = 用尽），这里必须取反，否则刚刷新就是 100% 全红。
            used = (1 - float(window["fraction"])) * 100
            items.append(QuotaItem(label=window["label"], type="progress", value=round(used, 1)))
            reset = window.get("reset")
            if reset:
                items.append(QuotaItem(label=window["label"], type="text", value=f"重置时间：{reset}"))
        return QuotaView(ok=True, items=items)

    def model_candidate_urls(self, account: UpstreamAccount) -> list[str]:
        return []
