from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import text

from app.assistant.sandbox import sandbox_manager
from app.capabilities import ensure_defaults
from app.config import get_settings, validate_app_secret_key
from app.db import get_engine, get_session_factory, init_db
from app.generation.service import generation_download_loop, generation_loop
from app.generation.service import reconcile_stuck as reconcile_stuck_generation
from app.mcp_server import McpRootEntrypoint, build_mcp_app, start_mcp_session
from app.offline.jobs import reconcile_stuck_jobs as reconcile_stuck_offline_jobs
from app.offline.jobs import start_offline_job_workers
from app.routers import (
    admin_accounts,
    admin_assistant,
    admin_auth,
    admin_benchmark,
    admin_benchmark_groups,
    admin_benchmark_history,
    admin_dashboard,
    admin_generation,
    admin_info,
    admin_integrations,
    admin_jobs,
    admin_keys,
    admin_leaderboard,
    admin_logs,
    admin_mcp_calls,
    admin_mcp_catalog,
    admin_mcp_deepseek,
    admin_mcp_diagrams,
    admin_mcp_docparse,
    admin_mcp_douyin,
    admin_mcp_info_reports,
    admin_mcp_keys,
    admin_mcp_knowledge,
    admin_mcp_knowledge_jobs,
    admin_mcp_pexafy,
    admin_mcp_sites,
    admin_public_gate,
    admin_references,
    admin_roles,
    admin_security,
    admin_skill_bundles,
    admin_skills,
    admin_tools,
    admin_usage_ingest,
    admin_users,
    capabilities_public,
    diagrams_public,
    douyin_public,
    external_mcp,
    health,
    info_public,
    info_report_public,
    local_agent,
    oauth,
    offline,
    oidc_auth,
    proxy,
    public_gate,
    share,
    sites_public,
    usage_ingest,
    voice_rooms,
)
from app.seed import seed_admin, seed_desktop_tools, seed_skill_categories
from app.services.client_meta import client_meta
from app.services.desktop_tools import reconcile_stuck_downloads
from app.services.docparse_retention import retention_loop as docparse_retention_loop
from app.services.douyin_retention import retention_loop as douyin_retention_loop
from app.services.external_mcp import cleanup_loop as external_mcp_cleanup_loop
from app.services.gateway_rate_limit import GatewayRateLimitMiddleware
from app.services.grok_oauth import cleanup_expired_oauth_states
from app.services.info_loop import start_info_workers
from app.services.info_public_gate import build_gate_dependency
from app.services.info_retention import retention_loop as info_retention_loop
from app.services.jobs import start_job_loops
from app.services.knowledge_jobs import reconcile_stuck_jobs as reconcile_stuck_knowledge_jobs
from app.services.knowledge_jobs import start_knowledge_job_workers
from app.services.knowledge_retention import retention_loop as knowledge_retention_loop
from app.services.log_content import content_worker
from app.services.mcp_logs import CallMeta, reset_call_meta, set_call_meta
from app.services.oidc import cleanup_expired_oidc_records
from app.services.permission_guard import require_admin_permission
from app.services.security_audit import SecurityAuditMiddleware, audit_worker
from app.services.security_retention import retention_loop as security_retention_loop
from app.services.site_retention import retention_loop as site_retention_loop
from app.services.voice_retention import voice_cleanup_loop
from app.static_assets import (
    FONT_CACHE,
    HASHED_ASSET_CACHE,
    MUTABLE_ASSET_CACHE,
    CachedStaticFiles,
    CompressTextMiddleware,
)


def _warm_up() -> None:
    """预热数据库连接与热点查询，避免重启后第一个用户承担冷启动开销。

    实测（正式服规模数据）：进程刚起时 /api/admin/dashboard 首次 121 ms，
    预热后 9 ms。这里把这份代价提前到启动阶段。
    """
    started = time.perf_counter()
    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT count(*) FROM request_logs"))
            connection.execute(text("SELECT coalesce(sum(total_tokens), 0) FROM request_logs"))
            connection.execute(
                text("SELECT id FROM leaderboard_snapshots ORDER BY id DESC LIMIT 1")
            )
        from app.services.model_caps import load_catalog_index

        load_catalog_index()
    except Exception:  # 预热失败不能影响启动
        pass
    elapsed_ms = (time.perf_counter() - started) * 1000
    if elapsed_ms > 50:
        print(f"[startup] 预热完成，用时 {elapsed_ms:.0f} ms")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    validate_app_secret_key(get_settings().app_secret_key)
    init_db()
    ensure_defaults()
    seed_admin()
    seed_skill_categories()
    seed_desktop_tools()
    session = get_session_factory()()
    try:
        reconcile_stuck_downloads(session)
        cleanup_expired_oauth_states(session)
        cleanup_expired_oidc_records(session)
        reconcile_stuck_knowledge_jobs(session)
        from app.capabilities.site.sites import reconcile_stuck as reconcile_stuck_site_versions

        reconcile_stuck_site_versions(session)
        from app.capabilities.douyin.jobs import reconcile_stuck as reconcile_stuck_douyin_jobs

        reconcile_stuck_douyin_jobs(session)
        reconcile_stuck_offline_jobs(session)
        reconcile_stuck_generation(session)
        from app.info.collector import reconcile_stuck_media

        reconcile_stuck_media(session)
        from app.services.info_ai import recover_stuck_scoring

        recover_stuck_scoring(session)
        session.commit()
    finally:
        session.close()
    await asyncio.to_thread(_warm_up)
    # MCP 的 session manager 必须由顶层 lifespan 启动：Starlette 不会运行 mounted
    # 子应用的 lifespan，否则鉴权通过后 handler 会因 task group 未初始化而 500。
    mcp_session = start_mcp_session()
    async with mcp_session.run():
        background_tasks = start_job_loops()
        background_tasks.append(asyncio.create_task(external_mcp_cleanup_loop()))
        # 知识库采集任务队列（入库 / 重新向量化）
        background_tasks.extend(start_knowledge_job_workers())
        # 离线下载的异步缓存队列（解析后后台缓存到服务器）
        background_tasks.extend(start_offline_job_workers())
        # 语音日志（段落/事件）会持续增长，挂一个每天跑一次的清理任务
        background_tasks.append(asyncio.create_task(voice_cleanup_loop()))
        # 知识库采集任务、调用日志与残留原文的保留期清理
        background_tasks.append(asyncio.create_task(knowledge_retention_loop()))
        background_tasks.append(asyncio.create_task(docparse_retention_loop()))
        background_tasks.append(asyncio.create_task(site_retention_loop()))
        background_tasks.append(asyncio.create_task(douyin_retention_loop()))
        # 资讯收集：定时采集 + 媒体转存 worker + 保留清理
        background_tasks.extend(start_info_workers())
        background_tasks.append(asyncio.create_task(info_retention_loop()))
        # 图片 / 视频生成：提交/轮询与结果转存分开，避免大文件下载阻塞任务推进
        background_tasks.append(asyncio.create_task(generation_loop()))
        background_tasks.append(asyncio.create_task(generation_download_loop()))
        # 安全中心：审计事件异步落库 + 保留期清理
        background_tasks.append(asyncio.create_task(audit_worker()))
        background_tasks.append(asyncio.create_task(security_retention_loop()))
        # AI 助手内置 Docker 沙箱：启动清理残留孤儿容器 + 后台空闲回收
        await sandbox_manager.cleanup_orphans()
        background_tasks.append(asyncio.create_task(sandbox_manager.reap_loop()))
        try:
            with content_worker():
                yield
        finally:
            await sandbox_manager.shutdown()
            for task in background_tasks:
                task.cancel()
            for task in background_tasks:
                with suppress(asyncio.CancelledError):
                    await task


app = FastAPI(
    title="AI一体化服务平台",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.include_router(health.router)
app.include_router(local_agent.router)
app.include_router(admin_auth.router)
app.include_router(oidc_auth.router)
# 管理接口统一挂在带功能权限守卫的父路由下。`/api/admin/login`、`/api/admin/me` 与签名令牌
# 资产路由（图片/视频素材、资讯媒体）不在此列，见下方单独挂载的 router。
admin_guard = APIRouter(dependencies=[Depends(require_admin_permission)])
for admin_router in (
    admin_users.router,
    admin_roles.router,
    admin_accounts.router,
    admin_usage_ingest.router,
    admin_assistant.router,
    admin_benchmark.router,
    admin_benchmark_groups.router,
    admin_benchmark_history.router,
    admin_keys.router,
    admin_leaderboard.router,
    admin_jobs.router,
    admin_logs.router,
    admin_dashboard.router,
    admin_info.router,
    admin_public_gate.router,
    admin_security.router,
    admin_integrations.router,
    admin_generation.router,
):
    admin_guard.include_router(admin_router)
app.include_router(admin_info.media_router)
app.include_router(admin_generation.asset_router)
app.include_router(admin_assistant.asset_router)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # 统一错误体，不外抛 Pydantic 的字段/类型明细，避免泄露技术栈。
    # 日志同样只记位置与类型，不记 input/ctx，避免把请求体里的密码等敏感值写进日志。
    details = [
        {"loc": list(error.get("loc", ())), "type": error.get("type")}
        for error in exc.errors()
    ]
    print(f"[validation] {request.method} {request.url.path}: {details}")
    return JSONResponse(status_code=422, content={"detail": "请求参数不合法"})


@app.middleware("http")
async def log_slow_requests(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    elapsed = time.perf_counter() - started
    threshold = get_settings().slow_request_seconds
    if threshold > 0 and elapsed >= threshold:
        print(f"[slow] {elapsed:.1f}s {request.method} {request.url.path} {response.status_code}")
    return response


for admin_router in (
    admin_skills.router,
    admin_skill_bundles.router,
    admin_tools.router,
    admin_mcp_keys.router,
    admin_mcp_catalog.router,
    admin_mcp_deepseek.router,
    admin_mcp_pexafy.router,
    admin_mcp_docparse.router,
    admin_mcp_sites.router,
    admin_mcp_douyin.router,
    admin_mcp_info_reports.router,
    admin_mcp_diagrams.router,
    admin_references.portrait_router,
    admin_references.pose_router,
    admin_references.costume_router,
    admin_references.handdraw_router,
    admin_mcp_knowledge.router,
    admin_mcp_knowledge_jobs.router,
    admin_mcp_calls.router,
):
    admin_guard.include_router(admin_router)
app.include_router(admin_references.portrait_media_router)
app.include_router(admin_references.pose_media_router)
app.include_router(admin_references.costume_media_router)
app.include_router(admin_references.handdraw_media_router)
app.include_router(admin_skills.download_router)
app.include_router(admin_skill_bundles.download_router)
app.include_router(admin_tools.download_router)
app.include_router(capabilities_public.router)
app.include_router(info_report_public.router)
app.include_router(oauth.router)
app.include_router(proxy.router)
app.include_router(share.router)
app.include_router(sites_public.router)
app.include_router(sites_public.hosting_router)
app.include_router(douyin_public.router)
app.include_router(diagrams_public.router)
app.include_router(info_public.router)
app.include_router(public_gate.router)
admin_guard.include_router(offline.router, prefix="/api/admin/offline")
admin_guard.include_router(offline.admin_router, prefix="/api/admin/offline")
admin_guard.include_router(voice_rooms.admin_router)
# 所有管理路由登记完毕后统一挂载（父路由在 include 时复制当前路由表）
app.include_router(admin_guard)
app.include_router(external_mcp.router)
app.include_router(external_mcp.admin_router)
app.include_router(
    offline.router,
    prefix="/api/public/offline",
    dependencies=[Depends(build_gate_dependency("offline"))],
)
app.include_router(offline.icon_router, prefix="/api/public/offline")
app.include_router(offline.download_router, prefix="/api/offline")
app.include_router(voice_rooms.public_router)
app.include_router(voice_rooms.router)
app.include_router(usage_ingest.router)
app.include_router(usage_ingest.download_router)
_mcp_asgi_app = build_mcp_app()
app.mount("/mcp", _mcp_asgi_app)
# 无尾斜杠的 /mcp 走显式路由，避免落到 SPA 兜底变 404
app.add_route("/mcp", McpRootEntrypoint(_mcp_asgi_app))


_SECRET_QUERY_NAMES = frozenset({"key", "api_key", "apikey", "token", "access_token", "password"})


def redact_secret_query(query: bytes) -> bytes:
    """把 query 里明显是密钥的参数值替换成 ***，用于进入 access log 前打码。"""
    if not query:
        return query
    changed = False
    parts: list[bytes] = []
    for part in query.split(b"&"):
        name, separator, value = part.partition(b"=")
        if separator and value and name.decode("ascii", "ignore").lower() in _SECRET_QUERY_NAMES:
            parts.append(name + b"=***")
            changed = True
        else:
            parts.append(part)
    return b"&".join(parts) if changed else query


class RedactMcpQueryMiddleware:
    """MCP 查询参数和文件下载令牌不进入 access log。

    原地改写 ``scope["query_string"]``：uvicorn access log 在响应时读取同一个 scope。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path == "/mcp" or path.startswith("/mcp/"):
                query = scope.get("query_string", b"")
                redacted = redact_secret_query(query)
                if redacted is not query:
                    scope["query_string"] = redacted
            elif path.startswith("/v1/external-mcp/artifacts/") and path.endswith("/download"):
                # Keep the original query for authentication, but not for Uvicorn's log.
                original = scope
                scope = dict(scope)
                original["query_string"] = b""
        await self.app(scope, receive, send)


class McpCallContextMiddleware:
    """把调用来源（传输方式、客户端 IP/UA、请求头）写入上下文，供 MCP 调用日志落库。

    只做廉价的信息提取（不发外呼），请求头在真正落库时才脱敏。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        headers = {
            key.decode("latin-1"): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        client = scope.get("client")
        peer = client[0] if client else None
        info = client_meta(headers, peer=peer)
        transport = "mcp" if path == "/mcp" or path.startswith("/mcp/") else "rest"
        token = set_call_meta(
            CallMeta(
                transport=transport,
                client_ip=info.get("client_ip"),
                user_agent=info.get("user_agent"),
                client_name=info.get("client_name"),
                headers=headers,
            )
        )
        try:
            await self.app(scope, receive, send)
        finally:
            reset_call_meta(token)


class DisableApiCacheMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = str(scope.get("path", ""))
        if scope["type"] != "http" or not path.startswith("/api/") or "/images/" in path:
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(McpCallContextMiddleware)
app.add_middleware(RedactMcpQueryMiddleware)
app.add_middleware(DisableApiCacheMiddleware)
app.add_middleware(SecurityAuditMiddleware)
app.add_middleware(GatewayRateLimitMiddleware)
# 最后添加，保证压缩在最外层：API JSON 与静态文本都会用到
app.add_middleware(CompressTextMiddleware, minimum_size=1024, compresslevel=5)


def _frontend_dist() -> Path:
    from app.config import get_settings

    configured = get_settings().frontend_dist
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "frontend" / "dist"


FRONTEND_DIST = _frontend_dist()
# 已知前端路由的顶层段（对照 frontend/src/App.tsx）；其余路径返回真 404。
SPA_SEGMENTS = frozenset(
    {
        "",
        "index.html",
        "login",
        "share",
        "voice",
        "accounts",
        "agents",
        "keys",
        "skills",
        "mcp-plaza",
        "tools",
        "info",
        "image-gen",
        "video-gen",
        "offline",
        "benchmark",
        "leaderboard",
        "jobs",
        "logs",
        "security",
    }
)
SPA_EXACT_PATHS = frozenset(
    {
        "auth/oidc/bind",
        "auth/oidc/complete",
    }
)


def is_spa_route(full_path: str) -> bool:
    """是否为已知前端路由（对照 SPA_SEGMENTS），未知路径应返回真 404。"""
    normalized = full_path.strip("/")
    if normalized in SPA_EXACT_PATHS:
        return True
    return full_path.split("/", 1)[0] in SPA_SEGMENTS


if FRONTEND_DIST.exists():
    no_cache_headers = {"Cache-Control": "no-cache"}
    icon_headers = {"Cache-Control": MUTABLE_ASSET_CACHE}
    # 这些文件构建后可能不存在（例如图标改版），缺失时返回 404 而不是 500
    ICON_FILES = frozenset(
        {
            "favicon.svg",
            "favicon.ico",
            "favicon.png",
            "apple-touch-icon.png",
            "pwa-192x192.png",
            "pwa-512x512.png",
            "icons.svg",
        }
    )
    PWA_FILES = frozenset({"manifest.webmanifest", "sw.js"})
    # dist 根目录下的独立脚本（如语音采集的 AudioWorklet）。
    # 不显式放行就会被 SPA 兜底成 index.html，浏览器拿它当模块加载会直接失败。
    ROOT_SCRIPT_FILES = frozenset(
        path.name
        for path in FRONTEND_DIST.glob("*.js")
        if path.is_file() and not path.name.startswith("workbox-")
    )

    # 文件名带内容哈希，可以永久强缓存；预压缩产物命中时直接发送
    app.mount(
        "/assets",
        CachedStaticFiles(directory=FRONTEND_DIST / "assets", cache_control=HASHED_ASSET_CACHE),
        name="assets",
    )
    # 自托管字体：不挂载就会被 SPA 兜底成 index.html，浏览器拿不到字体
    if (FRONTEND_DIST / "fonts").is_dir():
        app.mount(
            "/fonts",
            CachedStaticFiles(directory=FRONTEND_DIST / "fonts", cache_control=FONT_CACHE),
            name="fonts",
        )

    def _frontend_file(name: str, headers: dict[str, str]) -> FileResponse:
        path = (FRONTEND_DIST / name).resolve()
        if path.parent != FRONTEND_DIST.resolve() or not path.is_file():
            raise HTTPException(status_code=404, detail="Not Found")
        return FileResponse(path, headers=headers)

    @app.api_route("/favicon.svg", methods=["GET", "HEAD"])
    @app.api_route("/favicon.ico", methods=["GET", "HEAD"])
    @app.api_route("/favicon.png", methods=["GET", "HEAD"])
    @app.api_route("/apple-touch-icon.png", methods=["GET", "HEAD"])
    @app.api_route("/pwa-192x192.png", methods=["GET", "HEAD"])
    @app.api_route("/pwa-512x512.png", methods=["GET", "HEAD"])
    @app.api_route("/icons.svg", methods=["GET", "HEAD"])
    def frontend_icon(request: Request) -> FileResponse:
        name = request.url.path.lstrip("/")
        if name not in ICON_FILES:
            raise HTTPException(status_code=404, detail="Not Found")
        return _frontend_file(name, icon_headers)

    @app.api_route("/manifest.webmanifest", methods=["GET", "HEAD"])
    @app.api_route("/sw.js", methods=["GET", "HEAD"])
    def frontend_pwa_file(request: Request) -> FileResponse:
        name = request.url.path.lstrip("/")
        if name not in PWA_FILES:
            raise HTTPException(status_code=404, detail="Not Found")
        return _frontend_file(name, no_cache_headers)

    @app.api_route("/workbox-{filename}.js", methods=["GET", "HEAD"])
    def frontend_workbox_file(filename: str) -> FileResponse:
        if not filename.replace("-", "").isalnum():
            raise HTTPException(status_code=404, detail="Not Found")
        return _frontend_file(f"workbox-{filename}.js", no_cache_headers)

    @app.api_route("/voice-worklet.js", methods=["GET", "HEAD"])
    def frontend_root_script(request: Request) -> FileResponse:
        # AudioWorklet 必须拿到 application/javascript，返回 index.html 会让 addModule 直接失败
        name = request.url.path.lstrip("/")
        if name not in ROOT_SCRIPT_FILES:
            raise HTTPException(status_code=404, detail="Not Found")
        return _frontend_file(name, no_cache_headers)

    @app.api_route("/robots.txt", methods=["GET", "HEAD"])
    def frontend_robots() -> Response:
        return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")

    @app.api_route("/.well-known/security.txt", methods=["GET", "HEAD"])
    def frontend_security_txt() -> Response:
        # 未配置安全联系人时返回 404，避免给出无效联系方式。
        contact = (get_settings().security_contact or "").strip()
        if not contact:
            raise HTTPException(status_code=404, detail="Not Found")
        body = f"Contact: {contact}\nPreferred-Languages: zh, en\n"
        return Response(body, media_type="text/plain")

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    def spa(full_path: str, request: Request) -> FileResponse:
        # API 路径不能回落到 SPA，否则未注册的 POST 会变成 405 而不是 404。
        is_api = (
            full_path == "health"
            or full_path == "mcp"
            or full_path.startswith(("api/", "v1/", "anthropic/", "chat", "responses", "models", "mcp/"))
        )
        if is_api or request.method not in {"GET", "HEAD"}:
            raise HTTPException(status_code=404, detail="Not Found")
        # 只有已知前端路由才回 index.html，其余给真 404，避免把不存在的路径伪装成 200。
        if not is_spa_route(full_path):
            raise HTTPException(status_code=404, detail="Not Found")
        # 前端路由一律回 index.html，不把用户路径拼到磁盘上。
        return FileResponse(FRONTEND_DIST / "index.html", headers=no_cache_headers)
