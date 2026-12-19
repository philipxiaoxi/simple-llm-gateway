from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.clock import utcnow


class Base(DeclarativeBase):
    pass


class DeepSeekWebSettings(Base):
    __tablename__ = "deepseek_web_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("upstream_accounts.id", ondelete="SET NULL"))


class ExternalMcpService(Base):
    __tablename__ = "external_mcp_services"

    id: Mapped[str] = mapped_column(String(24), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    manifest: Mapped[str] = mapped_column(Text, default="")
    pending_manifest: Mapped[str] = mapped_column(Text, default="")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    heartbeat_since: Mapped[datetime | None] = mapped_column(DateTime)
    allow_assistant: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ExternalMcpHeartbeat(Base):
    __tablename__ = "external_mcp_heartbeats"

    service_id: Mapped[str] = mapped_column(ForeignKey("external_mcp_services.id"), primary_key=True)
    bucket: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    count: Mapped[int] = mapped_column(Integer)


class ExternalMcpCredential(Base):
    __tablename__ = "external_mcp_credentials"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    service_id: Mapped[str] = mapped_column(ForeignKey("external_mcp_services.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    digest: Mapped[str] = mapped_column(String(64), unique=True)
    prefix: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_by: Mapped[int] = mapped_column(Integer)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)


class ExternalMcpInstance(Base):
    __tablename__ = "external_mcp_instances"

    service_id: Mapped[str] = mapped_column(ForeignKey("external_mcp_services.id"), primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    credential_id: Mapped[str] = mapped_column(ForeignKey("external_mcp_credentials.id"), index=True)
    epoch: Mapped[str] = mapped_column(String(32))
    revision: Mapped[str] = mapped_column(String(64))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class ExternalMcpCall(Base):
    __tablename__ = "external_mcp_calls"
    __table_args__ = (Index("ix_external_mcp_queue", "service_id", "state", "deadline"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    service_id: Mapped[str] = mapped_column(ForeignKey("external_mcp_services.id"))
    revision: Mapped[str] = mapped_column(String(64))
    operation: Mapped[str] = mapped_column(String(32))
    arguments: Mapped[str] = mapped_column(Text)
    inputs: Mapped[str] = mapped_column(Text, default="[]")
    progress: Mapped[str | None] = mapped_column(Text)
    deadline: Mapped[datetime] = mapped_column(DateTime, index=True)
    state: Mapped[str] = mapped_column(String(16), default="queued")
    epoch: Mapped[str | None] = mapped_column(String(32))
    dispatch_id: Mapped[str | None] = mapped_column(String(32))
    result: Mapped[str | None] = mapped_column(Text)


class ExternalMcpInputFile(Base):
    __tablename__ = "external_mcp_input_files"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    service_id: Mapped[str] = mapped_column(ForeignKey("external_mcp_services.id"), index=True)
    mcp_key_id: Mapped[int] = mapped_column(Integer, index=True)
    # None for staged pre-uploads (reusable until expiry); set for inline multipart/base64 call uploads.
    call_id: Mapped[str | None] = mapped_column(String(32), index=True)
    filename: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(128))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class ExternalMcpArtifact(Base):
    __tablename__ = "external_mcp_artifacts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # Artifacts can remain downloadable after the short-lived call row is pruned.
    service_id: Mapped[str] = mapped_column(String(24), default="", index=True)
    call_id: Mapped[str] = mapped_column(String(32), index=True)
    dispatch_id: Mapped[str] = mapped_column(String(32))
    filename: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(128))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    # Points to the backing file ID on disk when deduplicated across calls of the same service.
    blob_id: Mapped[str | None] = mapped_column(String(32), index=True)
    upload_digest: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), default="pending")
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class ExternalMcpAudit(Base):
    __tablename__ = "external_mcp_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    service_id: Mapped[str] = mapped_column(ForeignKey("external_mcp_services.id"), index=True)
    actor_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(32))
    details: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Role(Base):
    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    # 内置角色（管理员）：权限恒为通配，不可编辑、不可删除
    builtin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 权限码列表的 JSON 文本，例如 ["accounts:view", "keys:create"]
    permissions_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class Admin(Base):
    __tablename__ = "admins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    # 绑定的角色；为空表示升级过渡期（按通配处理，见 services/permission_guard.py）
    role_id: Mapped[int | None] = mapped_column(ForeignKey("roles.id"), nullable=True, index=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class UpstreamAccount(Base):
    __tablename__ = "upstream_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(16), default="upstream", nullable=False)
    agent_route_id: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    auth_type: Mapped[str] = mapped_column(String(16), nullable=False)
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    website_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    risk_level: Mapped[str] = mapped_column(String(16), default="low", nullable=False)
    last_probe_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_probe_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_probe_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_probe_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    quota_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    quota_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    quota_mode: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    quota_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    quota_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quota_base_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    models_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    models_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    model_prefix: Mapped[str | None] = mapped_column(String(32), nullable=True)
    header_spoof: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 置顶账号在概览/列表中的自定义顺序；0 表示尚未手动排序
    pin_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    oauth_token: Mapped[OAuthToken | None] = relationship(back_populates="account", uselist=False)
    api_keys: Mapped[list[ApiKey]] = relationship(back_populates="account")
    key_links: Mapped[list[ApiKeyAccount]] = relationship(back_populates="account")


class GatewayAgent(Base):
    __tablename__ = "gateway_agents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="offline", nullable=False)
    last_connected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_disconnected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    routes: Mapped[list[GatewayAgentRoute]] = relationship(
        back_populates="agent", cascade="all, delete-orphan", order_by="GatewayAgentRoute.id"
    )


class GatewayAgentRoute(Base):
    __tablename__ = "gateway_agent_routes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("gateway_agents.id"), index=True, nullable=False)
    route_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    models_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    models_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    agent: Mapped[GatewayAgent] = relationship(back_populates="routes")


class OAuthToken(Base):
    __tablename__ = "oauth_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("upstream_accounts.id"), unique=True, nullable=False)
    access_token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    scope: Mapped[str | None] = mapped_column(String(512), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    account: Mapped[UpstreamAccount] = relationship(back_populates="oauth_token")


class OAuthState(Base):
    __tablename__ = "oauth_states"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    code_verifier: Mapped[str] = mapped_column(String(128), nullable=False)
    account_id: Mapped[int] = mapped_column(ForeignKey("upstream_accounts.id"), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (UniqueConstraint("key_hash"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    key_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(32), nullable=False)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("upstream_accounts.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    rpm_limit: Mapped[int] = mapped_column(Integer, default=400, server_default="400", nullable=False)
    concurrency_limit: Mapped[int] = mapped_column(Integer, default=200, server_default="200", nullable=False)
    # 中转请求是否落盘会话消息、思考内容与请求头；关闭后只保留统计元数据
    log_content_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    account: Mapped[UpstreamAccount | None] = relationship(back_populates="api_keys")
    account_links: Mapped[list[ApiKeyAccount]] = relationship(
        back_populates="api_key",
        cascade="all, delete-orphan",
        order_by="ApiKeyAccount.sort_order",
    )
    aliases: Mapped[list[ModelAlias]] = relationship(
        back_populates="api_key",
        cascade="all, delete-orphan",
        order_by="ModelAlias.id",
    )


class ApiKeyAccount(Base):
    __tablename__ = "api_key_accounts"
    __table_args__ = (UniqueConstraint("api_key_id", "account_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id", ondelete="CASCADE"), index=True, nullable=False)
    account_id: Mapped[int] = mapped_column(ForeignKey("upstream_accounts.id"), index=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    api_key: Mapped[ApiKey] = relationship(back_populates="account_links")
    account: Mapped[UpstreamAccount] = relationship(back_populates="key_links")


class ModelAlias(Base):
    __tablename__ = "model_aliases"
    __table_args__ = (UniqueConstraint("api_key_id", "alias"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id", ondelete="CASCADE"), index=True, nullable=False)
    alias: Mapped[str] = mapped_column(String(128), nullable=False)
    model_public_id: Mapped[str] = mapped_column(String(256), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    api_key: Mapped[ApiKey] = relationship(back_populates="aliases")


class RequestLog(Base):
    __tablename__ = "request_logs"
    __table_args__ = (Index("ix_request_logs_external_id", "external_id", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    account_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    account_source: Mapped[str] = mapped_column(String(16), default="upstream", nullable=False)
    api_key_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    api_key_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    protocol: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 请求时记录的模型解析链：客户端请求名 / 命中的别名 / 解析出的公开模型名。
    # 历史数据为空，详情页直接展示上游模型名（model 列）
    requested_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_alias: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_public_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    stream: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    http_status: Mapped[int] = mapped_column(Integer, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 上游错误详情（JSON）：端点、上游 HTTP / google.rpc 状态码、原始报文、请求 ID、
    # 额度恢复时间、重试过的地址等，用于在「记录审计」里定位问题。历史行为 NULL。
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 会话累计耗时：同一会话续写合并时逐次累加，用于「这段会话总共花了多久」
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 最近一次调用的耗时（监控口径）。历史合并行无法拆分单轮耗时，回填后为 NULL，
    # 统计时排除；单轮历史行回填为 latency_ms
    last_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 该条日志聚合的调用次数：新建为 1，每次续写合并 +1。历史行由回填脚本按写入批次近似，
    # 回填前为 NULL（统计按 1 计）
    turn_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 脱敏后的请求头（Authorization / x-api-key / Cookie 等打码）
    request_headers: Mapped[str | None] = mapped_column(Text, nullable=True)
    session_key: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip_location: Mapped[str | None] = mapped_column(String(128), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # 由 User-Agent 解析出的客户端标识（如 curl、OpenAI SDK）；认不出则为空
    client_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reasoning_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 外部导入去重键：agy:<对话ID>:<YYYY-MM-DD>:<model>；网关自身流量为 NULL
    external_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # 缓存命中的输入 Token（不计入 prompt/total）
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)

    account: Mapped[UpstreamAccount | None] = relationship(
        "UpstreamAccount",
        primaryjoin="foreign(RequestLog.account_id) == UpstreamAccount.id",
        viewonly=True,
    )
    api_key: Mapped[ApiKey | None] = relationship(
        "ApiKey",
        primaryjoin="foreign(RequestLog.api_key_id) == ApiKey.id",
        viewonly=True,
    )
    messages: Mapped[list[RequestLogMessage]] = relationship(
        back_populates="log",
        cascade="all, delete-orphan",
        order_by="RequestLogMessage.seq",
    )


class UsageIngestSource(Base):
    """本机用量采集端：一个令牌绑定一个上游账号。"""

    __tablename__ = "usage_ingest_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("upstream_accounts.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)  # 如「家里电脑」
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)  # crypto.hash_api_key
    token_prefix: Mapped[str] = mapped_column(String(16), nullable=False)  # crypto.key_prefix
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_client_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_batch_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class RequestLogMessage(Base):
    __tablename__ = "request_log_messages"
    __table_args__ = (
        UniqueConstraint("log_id", "seq"),
        Index("ix_request_log_messages_log_role_seq", "log_id", "role", "seq"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    log_id: Mapped[int] = mapped_column(ForeignKey("request_logs.id", ondelete="CASCADE"), index=True, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    content_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    log: Mapped[RequestLog] = relationship(back_populates="messages")


class BenchmarkRun(Base):
    __tablename__ = "benchmark_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    max_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    group_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    group_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    results: Mapped[list[BenchmarkResult]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="BenchmarkResult.id"
    )


class BenchmarkGroup(Base):
    __tablename__ = "benchmark_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    items: Mapped[list[BenchmarkGroupItem]] = relationship(
        back_populates="group", cascade="all, delete-orphan", order_by="BenchmarkGroupItem.id"
    )


class BenchmarkGroupItem(Base):
    __tablename__ = "benchmark_group_items"
    __table_args__ = (UniqueConstraint("group_id", "account_id", "model"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("benchmark_groups.id", ondelete="CASCADE"), index=True, nullable=False
    )
    account_id: Mapped[int] = mapped_column(Integer, nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)

    group: Mapped[BenchmarkGroup] = relationship(back_populates="items")


class BenchmarkResult(Base):
    __tablename__ = "benchmark_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("benchmark_runs.id", ondelete="CASCADE"), index=True, nullable=False)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False)
    account_name: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    timeout: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    first_token_ms: Mapped[float | None] = mapped_column(nullable=True)
    total_ms: Mapped[float | None] = mapped_column(nullable=True)
    output_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens_per_second: Mapped[float | None] = mapped_column(nullable=True)
    preview: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    run: Mapped[BenchmarkRun] = relationship(back_populates="results")


class SkillCategory(Base):
    __tablename__ = "skill_categories"
    __table_args__ = (UniqueConstraint("name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    keywords_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_protected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class SkillClassificationSettings(Base):
    __tablename__ = "skill_classification_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("upstream_accounts.id"), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    report_account_id: Mapped[int | None] = mapped_column(ForeignKey("upstream_accounts.id"), nullable=True)
    report_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    report_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class Skill(Base):
    __tablename__ = "skills"
    __table_args__ = (UniqueConstraint("slug"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    category: Mapped[str] = mapped_column(String(64), default="其他", nullable=False)
    platforms_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    license: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    author: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    storage_dir: Mapped[str] = mapped_column(String(160), nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skill_md: Mapped[str] = mapped_column(Text, default="", nullable=False)
    analysis_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    analysis_generated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class SkillBundle(Base):
    __tablename__ = "skill_bundles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class SkillBundleMember(Base):
    __tablename__ = "skill_bundle_members"
    __table_args__ = (UniqueConstraint("bundle_id", "skill_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bundle_id: Mapped[int] = mapped_column(ForeignKey("skill_bundles.id", ondelete="CASCADE"), nullable=False, index=True)
    skill_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class DesktopTool(Base):
    __tablename__ = "desktop_tools"
    __table_args__ = (UniqueConstraint("tool_id", "platform"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tool_id: Mapped[str] = mapped_column(String(80), nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    icon: Mapped[str | None] = mapped_column(String(256), nullable=True)
    script_name: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="not_downloaded", nullable=False)
    file_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    file_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    file_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class DesktopToolRun(Base):
    __tablename__ = "desktop_tool_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tool_id: Mapped[int] = mapped_column(Integer, ForeignKey("desktop_tools.id"), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DesktopToolRunLog(Base):
    __tablename__ = "desktop_tool_run_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, ForeignKey("desktop_tool_runs.id"), index=True, nullable=False)
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    line: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class LeaderboardSnapshot(Base):
    __tablename__ = "leaderboard_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_url: Mapped[str] = mapped_column(String(512), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    entries_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    source_updated_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class DashboardStatsSnapshot(Base):
    """概览图表的预计算快照。请求只读这一行，后台任务按间隔重算。"""

    __tablename__ = "dashboard_stats_snapshots"

    days: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class RequestLogDailyStats(Base):
    """请求日志的上海自然日增量聚合。

    历史日志只按天算一次；后台刷新只重算有新增/续写日志的日期，再从这些日行拼出
    7/14/30/90 天快照，避免每轮都重复扫完整张大表。
    """

    __tablename__ = "request_log_daily_stats"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    log_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    requests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    latency_sum: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    latency_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    models_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    accounts_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    keys_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    hourly_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    latency_hist_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class DashboardStatsMeta(Base):
    """概览增量聚合的源数据水位，成功后向前推进。"""

    __tablename__ = "dashboard_stats_meta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rollup_watermark: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rollup_schema: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class McpCallStatsSnapshot(Base):
    """MCP 调用图表的预计算快照。与概览图表的定时任务一起刷新，请求只读这一行。"""

    __tablename__ = "mcp_call_stats_snapshots"

    days: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class McpCallDailyStats(Base):
    """MCP 调用日志的上海自然日增量聚合。"""

    __tablename__ = "mcp_call_daily_stats"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    success: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    latency_sum: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    hourly_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    operations_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    latency_hist_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    latency_buckets_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class McpCallStatsMeta(Base):
    """MCP 调用增量聚合的源数据水位。"""

    __tablename__ = "mcp_call_stats_meta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rollup_watermark: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class ContentAuditFinding(Base):
    __tablename__ = "content_audit_findings"
    __table_args__ = (
        UniqueConstraint(
            "log_id",
            "message_seq",
            "category",
            "rule_key",
            "start_offset",
            name="uq_content_audit_finding",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    log_id: Mapped[int] = mapped_column(
        ForeignKey("request_logs.id", ondelete="CASCADE"), index=True, nullable=False
    )
    message_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    lexicon_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rule_key: Mapped[str] = mapped_column(String(128), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    excerpt: Mapped[str] = mapped_column(Text, nullable=False)
    start_offset: Mapped[int] = mapped_column(Integer, nullable=False)
    end_offset: Mapped[int] = mapped_column(Integer, nullable=False)
    api_key_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    api_key_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    account_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)


class ContentAuditScan(Base):
    __tablename__ = "content_audit_scans"

    log_id: Mapped[int] = mapped_column(
        ForeignKey("request_logs.id", ondelete="CASCADE"), primary_key=True
    )
    last_scanned_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_message_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    finding_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="ok", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class VoiceRoom(Base):
    """语音输入房间：手机与电脑通过房间配对，1 个房间 = N 个手机 + M 台电脑。"""

    __tablename__ = "voice_rooms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_id: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    join_code: Mapped[str] = mapped_column(String(8), unique=True, nullable=False)
    pin_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # ASR（实时语音识别）配置：供应商先写死阿里云，但字段保留以便将来切换
    asr_provider: Mapped[str] = mapped_column(String(32), default="aliyun_dashscope", nullable=False)
    asr_model: Mapped[str] = mapped_column(String(64), default="qwen-audio-3.0-asr-flash-streaming", nullable=False)
    disfluency_removal: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    max_recording_seconds: Mapped[int] = mapped_column(Integer, default=120, nullable=False)
    # AI 纠错配置：off 只用 ASR / error_fix 只纠错 / rewrite 允许书面化改写
    polish_mode: Mapped[str] = mapped_column(String(16), default="error_fix", nullable=False)
    polish_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    polish_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    polish_system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    polish_temperature: Mapped[float] = mapped_column(Float, default=0.2, nullable=False)
    phone_token_ttl_seconds: Mapped[int] = mapped_column(Integer, default=43200, nullable=False)
    log_partials: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class VoiceClient(Base):
    """房间成员：手机（phone）或电脑（desktop），按 client_uid 去重。"""

    __tablename__ = "voice_clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_pk: Mapped[int] = mapped_column(ForeignKey("voice_rooms.id", ondelete="CASCADE"), index=True, nullable=False)
    client_uid: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="offline", nullable=False)
    insert_mode: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_connected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_disconnected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class VoiceSession(Base):
    """一次录音会话：按下说话 → 松开（或超时/丢弃）。"""

    __tablename__ = "voice_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_uid: Mapped[str] = mapped_column(String(36), unique=True, index=True, nullable=False)
    room_pk: Mapped[int] = mapped_column(ForeignKey("voice_rooms.id", ondelete="CASCADE"), index=True, nullable=False)
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    client_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    asr_model: Mapped[str] = mapped_column(String(64), nullable=False)
    audio_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    audio_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    frame_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sentence_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    asr_usage_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_partial_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class VoiceSegment(Base):
    """文本段：语音输入的最小投递/替换单位，也是日志主体。"""

    __tablename__ = "voice_segments"
    __table_args__ = (UniqueConstraint("room_pk", "seq", name="uq_voice_segment_room_seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seg_uid: Mapped[str] = mapped_column(String(36), unique=True, index=True, nullable=False)
    session_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    room_pk: Mapped[int] = mapped_column(ForeignKey("voice_rooms.id", ondelete="CASCADE"), index=True, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    rev: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="partial", nullable=False)
    raw_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    polished_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    polish_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    polish_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    polish_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    polish_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    polish_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    asr_begin_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    asr_end_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deliver_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ack_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    first_ack_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class VoiceEvent(Base):
    """房间事件时间线：加入/离开、录音、识别、纠错、下发、回执、放弃。"""

    __tablename__ = "voice_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_pk: Mapped[int] = mapped_column(ForeignKey("voice_rooms.id", ondelete="CASCADE"), index=True, nullable=False)
    session_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    segment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    level: Mapped[str] = mapped_column(String(8), default="info", nullable=False)
    message: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)


class McpKey(Base):
    __tablename__ = "mcp_keys"
    __table_args__ = (UniqueConstraint("key_hash"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    key_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    rpm_limit: Mapped[int] = mapped_column(Integer, default=400, server_default="400", nullable=False)
    concurrency_limit: Mapped[int] = mapped_column(Integer, default=200, server_default="200", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    capabilities: Mapped[list[McpKeyCapability]] = relationship(
        back_populates="mcp_key",
        cascade="all, delete-orphan",
    )


class McpKeyCapability(Base):
    __tablename__ = "mcp_key_capabilities"
    __table_args__ = (UniqueConstraint("mcp_key_id", "capability_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mcp_key_id: Mapped[int] = mapped_column(ForeignKey("mcp_keys.id", ondelete="CASCADE"), index=True, nullable=False)
    capability_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # 该 Key 下此能力的专属配置（如生成能力用哪个模型），JSON 字符串
    config_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)

    mcp_key: Mapped[McpKey] = relationship(back_populates="capabilities")


class McpCallLog(Base):
    __tablename__ = "mcp_call_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    mcp_key_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    mcp_key_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mcp_key_prefix: Mapped[str | None] = mapped_column(String(32), nullable=True)
    capability_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    request_meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 以下为详情字段：历史记录为 NULL，界面按「未采集」降级展示
    transport: Mapped[str | None] = mapped_column(String(16), nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_headers: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    client_name: Mapped[str | None] = mapped_column(String(64), nullable=True)


class KnowledgeBase(Base):
    __tablename__ = "knowledge_bases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    scope: Mapped[str] = mapped_column(String(16), default="public", nullable=False)
    embedding_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    embedding_model: Mapped[str | None] = mapped_column(String(256), nullable=True)
    embedding_dimensions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    documents: Mapped[list[KnowledgeDocument]] = relationship(
        back_populates="base",
        cascade="all, delete-orphan",
    )


class KnowledgeBaseKey(Base):
    """restricted 知识库的 MCP Key 白名单。"""

    __tablename__ = "knowledge_base_keys"
    __table_args__ = (UniqueConstraint("kb_id", "mcp_key_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kb_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True, nullable=False
    )
    mcp_key_id: Mapped[int] = mapped_column(
        ForeignKey("mcp_keys.id", ondelete="CASCADE"), index=True, nullable=False
    )


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kb_id: Mapped[str] = mapped_column(ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True, nullable=False)
    source_name: Mapped[str] = mapped_column(String(256), default="paste.txt", nullable=False)
    content_size: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    content_hash: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    vector_status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    vector_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    base: Mapped[KnowledgeBase] = relationship(back_populates="documents")
    chunks: Mapped[list[KnowledgeChunk]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
    )


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"), index=True, nullable=False
    )
    kb_id: Mapped[str] = mapped_column(String(36), index=True, nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    source_name: Mapped[str] = mapped_column(String(256), default="", nullable=False)

    document: Mapped[KnowledgeDocument] = relationship(back_populates="chunks")


class KnowledgeIngestJob(Base):
    """知识库采集任务：入库（ingest）或重新向量化（reembed）。

    原文落盘保存，支持失败重试；进度写入本表，前端轮询展示。
    """

    __tablename__ = "knowledge_ingest_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kb_id: Mapped[str] = mapped_column(String(36), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), default="ingest", nullable=False)
    source_name: Mapped[str] = mapped_column(String(256), default="paste.txt", nullable=False)
    content_size: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True, nullable=False)
    stage: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    percent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    message: Mapped[str] = mapped_column(String(256), default="排队中", nullable=False)
    processed_chunks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_chunks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    document_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class DocParseJob(Base):
    """办公文档转 Markdown 任务。源文件与结果落在 DOC_PARSE_PATH。"""

    __tablename__ = "docparse_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    mcp_key_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    created_by: Mapped[str] = mapped_column(String(16), default="admin", nullable=False)
    source_name: Mapped[str] = mapped_column(String(256), default="upload.bin", nullable=False)
    source_ext: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    source_size: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True, nullable=False)
    stage: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    percent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    message: Mapped[str] = mapped_column(String(256), default="排队中", nullable=False)
    warnings_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    markdown_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ingest_job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    purged: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class Site(Base):
    """静态站点部署单元。文件按版本目录落在 SITE_DEPLOY_PATH。"""

    __tablename__ = "sites"
    __table_args__ = (UniqueConstraint("slug"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    access_mode: Mapped[str] = mapped_column(String(16), default="public", nullable=False)
    access_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    access_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    current_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    entry_file: Mapped[str] = mapped_column(String(128), default="index.html", nullable=False)
    spa_fallback: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    # 站点来源：upload（上传 zip）或 diagram（Archify 图表渲染）。用于列表分组与归属隔离。
    origin: Mapped[str] = mapped_column(String(16), default="upload", nullable=False)
    created_by: Mapped[str] = mapped_column(String(16), default="admin", nullable=False)
    mcp_key_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    total_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class SiteVersion(Base):
    """站点的一次不可变文件快照。状态：unpacking / ready / failed / duplicate。"""

    __tablename__ = "site_versions"
    __table_args__ = (UniqueConstraint("site_id", "version_no"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    site_id: Mapped[str] = mapped_column(
        ForeignKey("sites.id", ondelete="CASCADE"), index=True, nullable=False
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="unpacking", index=True, nullable=False)
    stage: Mapped[str] = mapped_column(String(16), default="stored", nullable=False)
    percent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    message: Mapped[str] = mapped_column(String(256), default="已接收，等待解包", nullable=False)
    reused_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    entry_file: Mapped[str] = mapped_column(String(128), default="index.html", nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    source_name: Mapped[str] = mapped_column(String(256), default="upload.zip", nullable=False)
    # diagram 版本：渲染类型、类型化 JSON 源与校验档位。源只存库，不进入发布目录。
    diagram_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    quality: Mapped[str | None] = mapped_column(String(16), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(16), default="admin", nullable=False)
    mcp_key_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    purged: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class DouyinJob(Base):
    """抖音视频/图集解析与转存任务。媒体文件落在 DOUYIN_MEDIA_PATH。"""

    __tablename__ = "douyin_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    mcp_key_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    created_by: Mapped[str] = mapped_column(String(16), default="admin", nullable=False)
    raw_input: Mapped[str] = mapped_column(Text, default="", nullable=False)
    source_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    aweme_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    extractor: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    kind: Mapped[str] = mapped_column(String(16), default="video", nullable=False)
    title: Mapped[str] = mapped_column(Text, default="", nullable=False)
    author_name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    author_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    cover_url: Mapped[str] = mapped_column(String(1024), default="", nullable=False)
    # 转存到本地的封面文件名与类型（历史任务为空，回退到远程 cover_url）
    cover_filename: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    cover_content_type: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    rehost: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True, nullable=False)
    stage: Mapped[str] = mapped_column(String(16), default="resolving", nullable=False)
    percent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    message: Mapped[str] = mapped_column(String(256), default="排队中", nullable=False)
    media_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    success_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    downloaded_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expected_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    media: Mapped[list[DouyinMedia]] = relationship(
        back_populates="job", cascade="all, delete-orphan", passive_deletes=True
    )


class DouyinMedia(Base):
    """抖音作品里的单个可下载媒体项。"""

    __tablename__ = "douyin_media"
    __table_args__ = (UniqueConstraint("job_id", "index_no"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        ForeignKey("douyin_jobs.id", ondelete="CASCADE"), index=True, nullable=False
    )
    index_no: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), default="video", nullable=False)
    remote_url: Mapped[str] = mapped_column(String(1024), default="", nullable=False)
    filename: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    purged: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)

    job: Mapped[DouyinJob] = relationship(back_populates="media")


class DouyinSettings(Base):
    """抖音下载的全局单例设置（TikHub 托管解析 API）。"""

    __tablename__ = "douyin_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # TikHub 托管解析 API：base_url 明文，api_key 加密（Fernet，APP_SECRET_KEY 派生密钥）
    tikhub_base_url: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    tikhub_api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    tikhub_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class PexafySettings(Base):
    __tablename__ = "pexafy_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)


class TikHubSettings(Base):
    """TikHub 凭据的全局单例设置，抖音下载与资讯收集共享。"""

    __tablename__ = "tikhub_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # base_url 明文，api_key 加密（Fernet，APP_SECRET_KEY 派生密钥）
    base_url: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class InfoSource(Base):
    """资讯收集的采集渠道（v1 为 Telegram 公开频道）。"""

    __tablename__ = "info_sources"
    __table_args__ = (UniqueConstraint("kind", "identifier"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="telegram", nullable=False)
    identifier: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    title: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    username: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # 频道头像仍是上游直链（会过期），前端加载失败时回退首字母头像
    avatar_url: Mapped[str] = mapped_column(String(1024), default="", nullable=False)
    # 上游是 "9.4M" 这类带单位字符串，原样保存不强行解析
    subscriber_count_text: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    poll_interval_seconds: Mapped[int] = mapped_column(Integer, default=86400, nullable=False)
    # 增量游标：已采到的最大 post_id
    cursor_after: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 反向补缺口的中断续传游标（上游不透明值，字符串存储）：非空表示还有更老的积压没补完
    sync_cursor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    # 刻意不做 delete-orphan 级联：删渠道默认保留内容（DB 侧 SET NULL），
    # 只有显式 purge_items 时由 collector.delete_source 主动删除内容与媒体文件。
    items: Mapped[list[InfoItem]] = relationship(back_populates="source", passive_deletes=True)


class InfoItem(Base):
    """一条采集到的资讯内容。必须有文本或媒体至少其一。"""

    __tablename__ = "info_items"
    __table_args__ = (UniqueConstraint("source_id", "external_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # 删除渠道时默认保留已采集内容（source_id 置空），只有显式 purge_items 才连带删除
    source_id: Mapped[str | None] = mapped_column(
        ForeignKey("info_sources.id", ondelete="SET NULL"), index=True, nullable=True
    )
    external_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    # text / image / video / mixed
    kind: Mapped[str] = mapped_column(String(16), default="text", index=True, nullable=False)
    text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    excerpt: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    permalink: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    author_name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    source_type: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    views: Mapped[int | None] = mapped_column(Integer, nullable=True)
    views_text: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reactions_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reactions_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_forwarded: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    link_preview_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cover_media_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # 纯文字封面的稳定随机种子：同一内容永远得到同一张封面
    cover_seed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # ready / media_pending / media_partial / failed（无任何可用媒体）
    status: Mapped[str] = mapped_column(String(16), default="ready", nullable=False)
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    is_hidden: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    # AI 判定：pending / processing / done / failed / skipped
    ai_status: Mapped[str] = mapped_column(String(16), default="pending", index=True, nullable=False)
    # ad / valuable / general / other
    ai_label: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    ai_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    ai_tags_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    ai_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    ai_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_scored_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 全文补全（微信公众号）：'' / pending / done / failed
    content_status: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    content_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 公众号正文 HTML（已清洗），用于详情页保留原排版；列表接口不下发
    content_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_featured: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    # 人工覆盖后，后续判定不再改写对应字段
    ai_featured_manual: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ai_hidden_manual: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    collected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    # 渠道被删除但内容保留时 source 为 None
    source: Mapped[InfoSource | None] = relationship(back_populates="items", passive_deletes=True)
    media: Mapped[list[InfoMedia]] = relationship(
        back_populates="item", cascade="all, delete-orphan", passive_deletes=True
    )


class InfoMedia(Base):
    """资讯条目下的单个媒体项（图片 / 视频 / 视频封面）。"""

    __tablename__ = "info_media"
    __table_args__ = (UniqueConstraint("item_id", "index_no"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    item_id: Mapped[str] = mapped_column(
        ForeignKey("info_items.id", ondelete="CASCADE"), index=True, nullable=False
    )
    index_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # image / video / poster
    kind: Mapped[str] = mapped_column(String(16), default="image", nullable=False)
    remote_url: Mapped[str] = mapped_column(String(1024), default="", nullable=False)
    filename: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 上游不给宽高，落盘时用 Pillow 探测真实尺寸，供瀑布流精确占位
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # pending / ready / failed
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    purged: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    item: Mapped[InfoItem] = relationship(back_populates="media")


class InfoAiSettings(Base):
    """资讯 AI 判定的全局单例设置。"""

    __tablename__ = "info_ai_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("upstream_accounts.id", ondelete="SET NULL"), nullable=True
    )
    model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    vision_max_images: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    max_image_bytes: Mapped[int] = mapped_column(Integer, default=5 * 1024 * 1024, nullable=False)
    feature_threshold: Mapped[int] = mapped_column(Integer, default=80, nullable=False)
    hide_ads: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    prompt_template: Mapped[str] = mapped_column(Text, default="", nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class InfoPublicSettings(Base):
    """公开页门禁的全局设置（按 scope 区分：info / offline 各自独立）。"""

    __tablename__ = "info_public_settings"
    __table_args__ = (UniqueConstraint("scope", name="uq_info_public_settings_scope"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[str] = mapped_column(String(32), default="info", nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    # 改口令时自增，旧会话令牌立即失效
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class InfoPublicSession(Base):
    """公开页门禁的解锁会话：水印短码与访问指纹，用于溯源。"""

    __tablename__ = "info_public_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[str] = mapped_column(String(32), default="info", nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(16), unique=True, nullable=False, index=True)
    ip: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    user_agent: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    gate_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 解锁所用口令的指纹（不存明文），用于定位泄露对应的是哪个密钥
    password_fingerprint: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class OfflineDownload(Base):
    """离线下载缓存：解析后在后台异步缓存到服务器，成功后供用户下载。

    status: queued（排队） / caching（缓存中） / ready（可下载） / failed（失败）。
    """

    __tablename__ = "offline_downloads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), default="", nullable=False, index=True)
    cache_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    subtitle: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    icon_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    icon_file: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    filename: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), default="application/octet-stream", nullable=False)
    stored_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    source: Mapped[str] = mapped_column(String(1024), default="", nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    hit_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="ready", nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(16), default="done", nullable=False)
    percent: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    message: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    bytes_downloaded: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    expected_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    request_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class GenerationProvider(Base):
    """图片 / 视频生成供应商的接入配置。

    「一行一个供应商」，接入新供应商只需新增一行，不用改表结构。代码侧的供应商定义
    （适配器 + 模型清单）在 `app/generation/providers/` 下自动发现。
    api_key 使用与其它凭据一致的 Fernet 加密存储。
    """

    __tablename__ = "generation_providers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 供应商代码：gsai / rightapi / ...
    provider: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    base_url: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 管理员手填的额外模型名（逗号 / 空格 / 换行分隔）。供应商的模型列表未必公开，
    # 例如 RightAPI 只在自家后台可见，允许在这里补名字而不用改代码。
    extra_models: Mapped[str] = mapped_column(Text, default="", nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class GenerationSettings(Base):
    """生成功能的全局单例设置：图片 / 视频默认使用的模型。"""

    __tablename__ = "generation_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    default_image_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    default_video_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    prompt_optimize_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    prompt_optimize_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prompt_optimize_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class GenerationTask(Base):
    """一次图片 / 视频生成任务，也是「作品」记录。

    status: queued（待提交） / submitting（提交中） / running（生成中） /
    succeeded（成功） / failed（失败） / violation（违规拦截）。
    """

    __tablename__ = "generation_tasks"
    __table_args__ = (
        Index("ix_generation_tasks_status_updated_at", "status", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    # 由 MCP 能力创建时归属的 Key（用于按 Key 隔离作品列表）
    mcp_key_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    prompt: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # 生成参数（比例 / 分辨率 / 时长等），原样透传供应商
    params_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True, nullable=False)
    progress: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 供应商返回的任务 id，用于查询结果
    upstream_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    assets: Mapped[list[GenerationAsset]] = relationship(
        back_populates="task", cascade="all, delete-orphan", passive_deletes=True
    )


class GenerationAsset(Base):
    """生成任务的参考文件（input）与生成结果（result）。

    参考文件在上传时落盘（role=input，task_id 可空，提交任务时回填）；结果是
    供应商返回的远程地址（role=result，status=pending），由后台转存到本地后
    才置为 ready，避免上游地址过期导致作品丢失。
    """

    __tablename__ = "generation_assets"
    __table_args__ = (
        Index("ix_generation_assets_role_status_created", "role", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str | None] = mapped_column(
        ForeignKey("generation_tasks.id", ondelete="CASCADE"), index=True, nullable=True
    )
    # input / result
    role: Mapped[str] = mapped_column(String(16), default="input", nullable=False)
    index_no: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # image / video / audio
    kind: Mapped[str] = mapped_column(String(16), default="image", nullable=False)
    remote_url: Mapped[str] = mapped_column(String(1024), default="", nullable=False)
    filename: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    # 图片结果的缩略图文件名（列表页用，避免每次加载原图）
    thumb_filename: Mapped[str | None] = mapped_column(String(256), nullable=True)
    content_type: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # pending / downloading / ready / failed
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    purged: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    task: Mapped[GenerationTask | None] = relationship(back_populates="assets")


class SecurityEvent(Base):
    """安全中心事件：登录审计、前端埋点、异常请求、认证突增统一落这一张表。"""

    __tablename__ = "security_events"
    __table_args__ = (
        Index("ix_security_events_created_at", "created_at"),
        Index("ix_security_events_type_created", "event_type", "created_at"),
        Index("ix_security_events_ip_created", "client_ip", "created_at"),
        Index("ix_security_events_severity_created", "severity", "created_at"),
        Index("ix_security_events_outcome_created", "outcome", "created_at"),
        Index("ix_security_events_client_created", "client_name", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # login_success / login_failure / login_locked / logout / admin_credential_change
    # / suspicious_request / auth_fail_burst / frontend_beacon
    event_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    severity: Mapped[str] = mapped_column(String(16), default="info", nullable=False)
    source: Mapped[str] = mapped_column(String(16), default="web", nullable=False)
    actor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 失败/锁定登录尝试的密码密文；成功登录与其余事件为空
    attempted_password_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip_location: Mapped[str | None] = mapped_column(String(128), nullable=True)
    location_trusted: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    location_rule: Mapped[str | None] = mapped_column(String(256), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    client_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    client_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 设备端归类：iPhone / iPad / Android / PC
    device_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 脱敏后的请求头（Authorization / Cookie 等打码）
    request_headers: Mapped[str | None] = mapped_column(Text, nullable=True)
    method: Mapped[str | None] = mapped_column(String(8), nullable=True)
    path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 后端响应结果：success（2xx/3xx）/ rejected（401/403/429）/ failed（其余 4xx/5xx）/ unknown
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    risk_tags: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class NavTabPreference(Base):
    """底部 Tab 配置。scope=default 为全站默认（admin_id 为空）；scope=user 为个人配置。"""

    __tablename__ = "nav_tab_preferences"
    __table_args__ = (
        Index("ix_nav_tab_preferences_scope_admin", "scope", "admin_id", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    admin_id: Mapped[int | None] = mapped_column(ForeignKey("admins.id"), nullable=True)
    paths_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AdminPreference(Base):
    """管理员界面偏好（主题等）。按账号存储，登录后跨设备同步。"""

    __tablename__ = "admin_preferences"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_id: Mapped[int] = mapped_column(ForeignKey("admins.id"), unique=True, nullable=False, index=True)
    # system（跟随系统）/ light / dark；未知值按 system 处理
    theme: Mapped[str] = mapped_column(String(16), default="system", nullable=False)
    # MCP 广场「我的收藏」：存能力 id 数组
    mcp_favorites_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    # 左侧导航「我的收藏」：存页面路径数组，按收藏顺序排列
    nav_favorites_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

class ReferenceAsset(Base):
    """管理员添加到参考库的本地图片。上游同步只更新缓存，不修改本表。"""

    __tablename__ = "reference_assets"
    __table_args__ = (Index("ix_reference_assets_kind_created", "kind", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    group_name: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    category: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    detail: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    tags_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    prompt: Mapped[str] = mapped_column(Text, default="", nullable=False)
    adult: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    image_path: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    thumb_path: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    width: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    height: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class SecuritySettings(Base):
    """安全中心配置：常用登录地点白名单与 IP/CIDR 白名单。单行表（id=1）。"""

    __tablename__ = "security_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    location_check_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    trusted_locations_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    ip_allowlist_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AssistantSettings(Base):
    """站内 AI 助手的全局单例设置。模型复用上游账号，不单独存密钥。"""

    __tablename__ = "assistant_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    system_prompt: Mapped[str] = mapped_column(Text, default="", nullable=False)
    temperature: Mapped[float] = mapped_column(Float, default=0.7, nullable=False)
    max_tokens: Mapped[int] = mapped_column(Integer, default=16384, nullable=False)
    max_tool_rounds: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    history_message_limit: Mapped[int] = mapped_column(Integer, default=300, nullable=False)
    allow_external_mcp: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    external_mcp_allowlist_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    allow_deepseek_web: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    allow_deepseek_media: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    allow_sandbox: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sandbox_allow_network: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sandbox_require_approval: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    default_execution_mode: Mapped[str] = mapped_column(String(16), default="approval", nullable=False)
    model_presets_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AssistantSuggestionCache(Base):
    """助手快捷建议的长期缓存：历史摘要不变时直接复用，不重复调用模型。"""

    __tablename__ = "assistant_suggestion_cache"

    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admins.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    history_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    items_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AssistantConversation(Base):
    """一个管理员的助手会话，消息按 id 顺序追加。"""

    __tablename__ = "assistant_conversations"
    __table_args__ = (Index("ix_assistant_conversations_admin_updated", "admin_id", "updated_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admins.id", ondelete="CASCADE"), index=True, nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), default="新对话", nullable=False)
    override_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    override_model: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    enabled_skills_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    context_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    summary_until_message_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AssistantAttachment(Base):
    """助手会话附件（用户上传的文件/图片，或工具产出可接力的产物引用）。"""

    __tablename__ = "assistant_attachments"
    __table_args__ = (
        Index("ix_assistant_attachments_admin_conv", "admin_id", "conversation_id"),
        Index("ix_assistant_attachments_expires_at", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admins.id", ondelete="CASCADE"), index=True, nullable=False
    )
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey("assistant_conversations.id", ondelete="CASCADE"), nullable=True
    )
    filename: Mapped[str] = mapped_column(String(256), nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), default="application/octet-stream", nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    source: Mapped[str] = mapped_column(String(24), default="upload", nullable=False)
    meta_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AssistantMessage(Base):
    """助手会话中的一条消息。assistant 消息可带 tool_calls，tool 消息用 tool_call_id 关联。"""

    __tablename__ = "assistant_messages"
    __table_args__ = (Index("ix_assistant_messages_conversation_id_id", "conversation_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("assistant_conversations.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    tool_calls_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tool_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    meta_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AssistantIdentity(Base):
    """管理员关联的历史隐藏 MCP Key；保留用于从 MCP Key 列表隐藏旧助手密钥。"""

    __tablename__ = "assistant_identities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admins.id", ondelete="CASCADE"), unique=True, nullable=False, index=True
    )
    mcp_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("mcp_keys.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AssistantApproval(Base):
    """助手发起的写操作审批。只读接口直接执行，POST/PUT/PATCH/DELETE 先落审批。"""

    __tablename__ = "assistant_approvals"
    __table_args__ = (Index("ix_assistant_approvals_conversation_status", "conversation_id", "status"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("assistant_conversations.id", ondelete="CASCADE"), nullable=False
    )
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admins.id", ondelete="CASCADE"), index=True, nullable=False
    )
    tool_call_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    api_id: Mapped[str] = mapped_column(String(512), nullable=False)
    method: Mapped[str] = mapped_column(String(8), nullable=False)
    path: Mapped[str] = mapped_column(String(512), nullable=False)
    path_params_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    query_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    body_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    summary: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class UserOidcBinding(Base):
    """本地账号与 OIDC 身份的显式绑定关系。严禁按邮箱/用户名自动绑定。"""

    __tablename__ = "user_oidc_bindings"
    __table_args__ = (
        UniqueConstraint("oidc_issuer", "oidc_sub", name="uq_user_oidc_bindings_issuer_sub"),
        UniqueConstraint("oidc_issuer", "local_user_id", name="uq_user_oidc_bindings_issuer_local_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    oidc_issuer: Mapped[str] = mapped_column(String(256), nullable=False)
    oidc_sub: Mapped[str] = mapped_column(String(256), nullable=False)
    local_user_id: Mapped[int] = mapped_column(
        ForeignKey("admins.id", ondelete="CASCADE"), nullable=False, index=True
    )
    oidc_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    oidc_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    oidc_email: Mapped[str | None] = mapped_column(String(256), nullable=True)
    oidc_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class OidcAuthState(Base):
    """单次 OIDC 登录事务的防 CSRF/重放状态与 PKCE S256 校验参数。"""

    __tablename__ = "oidc_auth_states"

    state: Mapped[str] = mapped_column(String(128), primary_key=True)
    tx_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    code_verifier: Mapped[str] = mapped_column(String(256), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String(512), nullable=False)
    next_path: Mapped[str] = mapped_column(String(512), default="/", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class OidcPendingBind(Base):
    """首次 OIDC 登录未绑定时的短期一次性待绑定票据。"""

    __tablename__ = "oidc_pending_binds"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    oidc_issuer: Mapped[str] = mapped_column(String(256), nullable=False)
    oidc_sub: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    oidc_sid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    oidc_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    oidc_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    oidc_email: Mapped[str | None] = mapped_column(String(256), nullable=True)
    oidc_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    oidc_groups_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    id_token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    access_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_path: Mapped[str] = mapped_column(String(512), default="/", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class OidcSession(Base):
    """服务端保存的 OIDC 会话与加密凭据（id_token / refresh_token），用于单点退出与令牌轮换。"""

    __tablename__ = "oidc_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    local_user_id: Mapped[int] = mapped_column(
        ForeignKey("admins.id", ondelete="CASCADE"), nullable=False, index=True
    )
    oidc_issuer: Mapped[str] = mapped_column(String(256), nullable=False)
    oidc_sub: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    oidc_sid: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    id_token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    access_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class OidcExchangeCode(Base):
    """回调成功后交给前端换取本地 JWT 的一次性短期票据，避免 JWT 出现在 URL 中。"""

    __tablename__ = "oidc_exchange_codes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    local_user_id: Mapped[int] = mapped_column(
        ForeignKey("admins.id", ondelete="CASCADE"), nullable=False
    )
    oidc_session_id: Mapped[str] = mapped_column(
        ForeignKey("oidc_sessions.id", ondelete="CASCADE"), nullable=False
    )
    next_path: Mapped[str] = mapped_column(String(512), default="/", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
