from __future__ import annotations

import contextlib
import time
import traceback
from collections.abc import Generator
from datetime import date

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.clock import utcnow
from app.config import get_settings
from app.models import Base

_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        settings = get_settings()
        # SQLite 用 NullPool：每个 Session 自建连接，用完即关。
        # 默认 QueuePool 只有 5+10 个槽，长请求占满后新请求会堵 30 秒，事件循环一起卡住。
        _engine = create_engine(
            settings.database_url,
            connect_args={"check_same_thread": False},
            poolclass=NullPool,
        )

        @event.listens_for(_engine, "checkout")
        def _mark_checkout(_dbapi_connection, connection_record, _connection_proxy) -> None:  # type: ignore[no-untyped-def]
            connection_record.info["checked_out_at"] = time.monotonic()
            connection_record.info["checkout_stack"] = "".join(traceback.format_stack(limit=12))

        @event.listens_for(_engine, "checkin")
        def _log_long_hold(_dbapi_connection, connection_record) -> None:  # type: ignore[no-untyped-def]
            started = connection_record.info.pop("checked_out_at", None)
            stack = connection_record.info.pop("checkout_stack", "")
            threshold = get_settings().db_long_hold_seconds
            if started is None or threshold <= 0:
                return
            held = time.monotonic() - started
            if held < threshold:
                return
            print(f"[db-hold] {held:.1f}s\n{stack}")

        @event.listens_for(_engine, "connect")
        def _set_sqlite_pragma(database_api_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
            cursor = database_api_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=10000")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA cache_size=-65536")
            cursor.execute("PRAGMA mmap_size=268435456")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine(), autoflush=False, autocommit=False)
    return _SessionLocal


def init_db() -> None:
    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    # 旧库会重建 api_keys 表（account_id 改为可空），必须在补列之前完成，
    # 否则重建会丢掉 _ensure_columns 刚落下的限速与日志开关字段。
    _ensure_api_keys_account_id_nullable(engine)
    _ensure_columns(engine)
    _migrate_douyin_settings_to_tikhub(engine)
    _migrate_info_poll_interval(engine)
    _migrate_generation_capabilities(engine)
    _ensure_info_items_source_nullable(engine)
    _ensure_request_logs_have_no_parent_fks(engine)
    _ensure_usage_ingest_columns(engine)
    _migrate_antigravity_usage_cache_in_prompt(engine)
    _migrate_antigravity_default_base_url(engine)
    _ensure_knowledge_fts(engine)
    _ensure_security_tables(engine)
    _seed_admin_roles(engine)


def _ensure_usage_ingest_columns(engine: Engine) -> None:
    """Antigravity 本机用量导入所需的请求日志列与唯一索引（幂等）。"""
    with engine.begin() as connection:
        columns = {row[1] for row in connection.execute(text("PRAGMA table_info(request_logs)"))}
        if not columns:
            return
        if "external_id" not in columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN external_id VARCHAR(200)"))
        if "cache_read_tokens" not in columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN cache_read_tokens INTEGER"))
        connection.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_request_logs_external_id "
                "ON request_logs (external_id)"
            )
        )


def _migrate_antigravity_usage_cache_in_prompt(engine: Engine) -> None:
    """一次性把旧 Antigravity 导入行对齐为「缓存命中计入输入/总量」口径。"""
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS app_migrations "
                "(key VARCHAR(64) PRIMARY KEY, applied_at DATETIME)"
            )
        )
        done = connection.execute(
            text("SELECT 1 FROM app_migrations WHERE key = :key"),
            {"key": "antigravity_cache_in_prompt_v1"},
        ).first()
        if done is not None:
            return
        columns = {row[1] for row in connection.execute(text("PRAGMA table_info(request_logs)"))}
        affected_days: list[str] = []
        if {"cache_read_tokens", "external_id"} <= columns:
            affected_days = [
                str(row[0])
                for row in connection.execute(
                    text(
                        "SELECT DISTINCT strftime('%Y-%m-%d', created_at, '+8 hours') "
                        "FROM request_logs "
                        "WHERE protocol = 'antigravity' AND external_id IS NOT NULL "
                        "AND COALESCE(cache_read_tokens, 0) > 0"
                    )
                ).fetchall()
                if row[0]
            ]
            connection.execute(
                text(
                    "UPDATE request_logs SET "
                    "prompt_tokens = COALESCE(prompt_tokens, 0) + COALESCE(cache_read_tokens, 0), "
                    "total_tokens = COALESCE("
                    "total_tokens, COALESCE(prompt_tokens, 0) + COALESCE(completion_tokens, 0)"
                    ") + COALESCE(cache_read_tokens, 0) "
                    "WHERE protocol = 'antigravity' AND external_id IS NOT NULL "
                    "AND COALESCE(cache_read_tokens, 0) > 0"
                )
            )
        connection.execute(
            text(
                "INSERT OR IGNORE INTO app_migrations (key, applied_at) VALUES (:key, :applied_at)"
            ),
            {"key": "antigravity_cache_in_prompt_v1", "applied_at": utcnow()},
        )
    if affected_days:
        from app.services.dashboard_stats import recompute_days

        session = Session(bind=engine)
        try:
            recompute_days(session, {date.fromisoformat(day) for day in affected_days})
        except Exception:
            session.rollback()
        finally:
            session.close()


def _migrate_antigravity_default_base_url(engine: Engine) -> None:
    """Antigravity 默认端点改为 daily 优先后，老账号里写死的旧默认值一并换掉。

    只改「恰好等于旧默认 prod 端点」的行；用户手填的其他地址（比如自建代理）保持不动。
    幂等：重复执行时没有匹配行，不会产生额外写入。
    """
    old_default = "https://cloudcode-pa.googleapis.com"
    new_default = "https://daily-cloudcode-pa.googleapis.com"
    with engine.begin() as connection:
        columns = {row[1] for row in connection.execute(text("PRAGMA table_info(upstream_accounts)"))}
        if "base_url" not in columns:
            return
        connection.execute(
            text(
                "UPDATE upstream_accounts SET base_url = :new_default "
                "WHERE provider = 'antigravity' AND base_url = :old_default"
            ),
            {"new_default": new_default, "old_default": old_default},
        )


def _ensure_security_tables(engine: Engine) -> None:
    """安全中心表：create_all 已建表，这里补齐索引、列与单行配置默认值（幂等）。"""
    with engine.begin() as connection:
        columns = {row[1] for row in connection.execute(text("PRAGMA table_info(security_events)"))}
        for column, statement in {
            "client_version": "ALTER TABLE security_events ADD COLUMN client_version VARCHAR(64)",
            "device_type": "ALTER TABLE security_events ADD COLUMN device_type VARCHAR(16)",
            "request_headers": "ALTER TABLE security_events ADD COLUMN request_headers TEXT",
            "outcome": "ALTER TABLE security_events ADD COLUMN outcome VARCHAR(16)",
        }.items():
            if column not in columns:
                connection.execute(text(statement))
        for index_name, index_columns in (
            ("ix_security_events_created_at", "created_at"),
            ("ix_security_events_type_created", "event_type, created_at"),
            ("ix_security_events_ip_created", "client_ip, created_at"),
            ("ix_security_events_severity_created", "severity, created_at"),
            ("ix_security_events_outcome_created", "outcome, created_at"),
            ("ix_security_events_client_created", "client_name, created_at"),
        ):
            connection.execute(
                text(f"CREATE INDEX IF NOT EXISTS {index_name} ON security_events ({index_columns})")
            )
        connection.execute(
            text(
                "INSERT INTO security_settings (id, location_check_enabled, trusted_locations_json, "
                "ip_allowlist_json, updated_at) SELECT 1, 1, '[]', '[]', CURRENT_TIMESTAMP "
                "WHERE NOT EXISTS (SELECT 1 FROM security_settings WHERE id = 1)"
            )
        )


def _ensure_knowledge_fts(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_chunks_fts USING fts5(
                    text,
                    chunk_id UNINDEXED,
                    kb_id UNINDEXED,
                    document_id UNINDEXED,
                    source_name UNINDEXED
                )
                """
            )
        )
        kb_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(knowledge_bases)"))}
        if kb_columns:
            if "embedding_account_id" not in kb_columns:
                connection.execute(text("ALTER TABLE knowledge_bases ADD COLUMN embedding_account_id INTEGER"))
            if "embedding_model" not in kb_columns:
                connection.execute(text("ALTER TABLE knowledge_bases ADD COLUMN embedding_model VARCHAR(256)"))
            if "embedding_dimensions" not in kb_columns:
                connection.execute(text("ALTER TABLE knowledge_bases ADD COLUMN embedding_dimensions INTEGER"))
            if "scope" not in kb_columns:
                connection.execute(
                    text("ALTER TABLE knowledge_bases ADD COLUMN scope VARCHAR(16) DEFAULT 'public' NOT NULL")
                )
        doc_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(knowledge_documents)"))}
        if doc_columns and "content_hash" not in doc_columns:
            connection.execute(text("ALTER TABLE knowledge_documents ADD COLUMN content_hash VARCHAR(64)"))


def _ensure_columns(engine: Engine) -> None:
    account_statements = {
        "source": "ALTER TABLE upstream_accounts ADD COLUMN source VARCHAR(16) DEFAULT 'upstream' NOT NULL",
        "agent_route_id": "ALTER TABLE upstream_accounts ADD COLUMN agent_route_id VARCHAR(128)",
        "models_json": "ALTER TABLE upstream_accounts ADD COLUMN models_json TEXT",
        "models_updated_at": "ALTER TABLE upstream_accounts ADD COLUMN models_updated_at DATETIME",
        "risk_level": "ALTER TABLE upstream_accounts ADD COLUMN risk_level VARCHAR(16) DEFAULT 'low' NOT NULL",
        "website_url": "ALTER TABLE upstream_accounts ADD COLUMN website_url VARCHAR(512)",
        "model_prefix": "ALTER TABLE upstream_accounts ADD COLUMN model_prefix VARCHAR(32)",
        "header_spoof": "ALTER TABLE upstream_accounts ADD COLUMN header_spoof VARCHAR(16) DEFAULT 'none' NOT NULL",
        "pinned": "ALTER TABLE upstream_accounts ADD COLUMN pinned BOOLEAN DEFAULT 0 NOT NULL",
        "pin_order": "ALTER TABLE upstream_accounts ADD COLUMN pin_order INTEGER DEFAULT 0 NOT NULL",
        "quota_mode": "ALTER TABLE upstream_accounts ADD COLUMN quota_mode VARCHAR(32) DEFAULT 'none' NOT NULL",
        "quota_token_encrypted": "ALTER TABLE upstream_accounts ADD COLUMN quota_token_encrypted TEXT",
        "quota_user_id": "ALTER TABLE upstream_accounts ADD COLUMN quota_user_id VARCHAR(64)",
        "quota_base_url": "ALTER TABLE upstream_accounts ADD COLUMN quota_base_url VARCHAR(512)",
    }
    skill_settings_statements = {
        "report_account_id": "ALTER TABLE skill_classification_settings ADD COLUMN report_account_id INTEGER",
        "report_model": "ALTER TABLE skill_classification_settings ADD COLUMN report_model VARCHAR(128)",
        "report_enabled": "ALTER TABLE skill_classification_settings ADD COLUMN report_enabled BOOLEAN DEFAULT 0 NOT NULL",
    }
    skill_statements = {
        "analysis_json": "ALTER TABLE skills ADD COLUMN analysis_json TEXT",
        "analysis_generated_at": "ALTER TABLE skills ADD COLUMN analysis_generated_at DATETIME",
    }
    preference_statements = {
        "mcp_favorites_json": "ALTER TABLE admin_preferences ADD COLUMN mcp_favorites_json TEXT DEFAULT '[]' NOT NULL",
        "nav_favorites_json": "ALTER TABLE admin_preferences ADD COLUMN nav_favorites_json TEXT DEFAULT '[]' NOT NULL",
    }
    with engine.begin() as connection:
        account_columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(upstream_accounts)"))
        }
        external_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(external_mcp_services)"))}
        if "deleted_at" not in external_columns:
            connection.execute(text("ALTER TABLE external_mcp_services ADD COLUMN deleted_at DATETIME"))
        if "heartbeat_since" not in external_columns:
            connection.execute(text("ALTER TABLE external_mcp_services ADD COLUMN heartbeat_since DATETIME"))
        if "allow_assistant" not in external_columns:
            connection.execute(
                text("ALTER TABLE external_mcp_services ADD COLUMN allow_assistant BOOLEAN DEFAULT 1 NOT NULL")
            )
        external_call_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(external_mcp_calls)"))}
        if external_call_columns and "inputs" not in external_call_columns:
            connection.execute(text("ALTER TABLE external_mcp_calls ADD COLUMN inputs TEXT DEFAULT '[]' NOT NULL"))
        if external_call_columns and "progress" not in external_call_columns:
            connection.execute(text("ALTER TABLE external_mcp_calls ADD COLUMN progress TEXT"))
        external_artifact_columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(external_mcp_artifacts)"))
        }
        if external_artifact_columns and "service_id" not in external_artifact_columns:
            connection.execute(text("ALTER TABLE external_mcp_artifacts ADD COLUMN service_id VARCHAR(24) DEFAULT '' NOT NULL"))
        if external_artifact_columns and "sha256" not in external_artifact_columns:
            connection.execute(text("ALTER TABLE external_mcp_artifacts ADD COLUMN sha256 VARCHAR(64)"))
        if external_artifact_columns and "blob_id" not in external_artifact_columns:
            connection.execute(text("ALTER TABLE external_mcp_artifacts ADD COLUMN blob_id VARCHAR(32)"))
        added_header_spoof = "header_spoof" not in account_columns
        for column, statement in account_statements.items():
            if column not in account_columns:
                connection.execute(text(statement))
        if added_header_spoof:
            connection.execute(
                text("UPDATE upstream_accounts SET header_spoof = 'grok' WHERE provider = 'grok'")
            )
            connection.execute(
                text(
                    "UPDATE upstream_accounts SET header_spoof = 'opencode' WHERE provider = 'opencode_go'"
                )
            )
        settings_columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(skill_classification_settings)"))
        }
        for column, statement in skill_settings_statements.items():
            if column not in settings_columns:
                connection.execute(text(statement))
        skill_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(skills)"))}
        for column, statement in skill_statements.items():
            if column not in skill_columns:
                connection.execute(text(statement))
        preference_columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(admin_preferences)"))
        }
        for column, statement in preference_statements.items():
            if column not in preference_columns:
                connection.execute(text(statement))
        daily_stats_columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(request_log_daily_stats)"))
        }
        if daily_stats_columns and "keys_json" not in daily_stats_columns:
            connection.execute(
                text("ALTER TABLE request_log_daily_stats ADD COLUMN keys_json TEXT DEFAULT '{}' NOT NULL")
            )
        stats_meta_columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(dashboard_stats_meta)"))
        }
        if stats_meta_columns and "rollup_schema" not in stats_meta_columns:
            connection.execute(
                text("ALTER TABLE dashboard_stats_meta ADD COLUMN rollup_schema INTEGER DEFAULT 0 NOT NULL")
            )
        # 网关限速：按 Key 的 RPM 与并发额度（0 表示不限）
        for table in ("api_keys", "mcp_keys"):
            key_columns = {row[1] for row in connection.execute(text(f"PRAGMA table_info({table})"))}
            if not key_columns:
                continue
            if "rpm_limit" not in key_columns:
                connection.execute(
                    text(f"ALTER TABLE {table} ADD COLUMN rpm_limit INTEGER DEFAULT 400 NOT NULL")
                )
            if "concurrency_limit" not in key_columns:
                connection.execute(
                    text(f"ALTER TABLE {table} ADD COLUMN concurrency_limit INTEGER DEFAULT 200 NOT NULL")
                )
        api_key_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(api_keys)"))}
        if api_key_columns and "log_content_enabled" not in api_key_columns:
            connection.execute(
                text("ALTER TABLE api_keys ADD COLUMN log_content_enabled BOOLEAN DEFAULT 1 NOT NULL")
            )
        generation_provider_columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(generation_providers)"))
        }
        if generation_provider_columns and "extra_models" not in generation_provider_columns:
            connection.execute(
                text("ALTER TABLE generation_providers ADD COLUMN extra_models TEXT DEFAULT '' NOT NULL")
            )
        generation_settings_columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(generation_settings)"))
        }
        generation_settings_statements = {
            "prompt_optimize_enabled": (
                "ALTER TABLE generation_settings ADD COLUMN prompt_optimize_enabled BOOLEAN DEFAULT 0 NOT NULL"
            ),
            "prompt_optimize_account_id": (
                "ALTER TABLE generation_settings ADD COLUMN prompt_optimize_account_id INTEGER"
            ),
            "prompt_optimize_model": (
                "ALTER TABLE generation_settings ADD COLUMN prompt_optimize_model VARCHAR(128) DEFAULT '' NOT NULL"
            ),
        }
        for column, statement in generation_settings_statements.items():
            if generation_settings_columns and column not in generation_settings_columns:
                connection.execute(text(statement))
        connection.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_upstream_accounts_agent_route_id ON upstream_accounts (agent_route_id)")
        )
        connection.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_gateway_agents_agent_id ON gateway_agents (agent_id)")
        )
        connection.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_gateway_agent_routes_route_id ON gateway_agent_routes (route_id)")
        )
        log_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(request_logs)"))}
        if "updated_at" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN updated_at DATETIME"))
        if "session_key" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN session_key VARCHAR(128)"))
        for column, statement in {
            "client_ip": "ALTER TABLE request_logs ADD COLUMN client_ip VARCHAR(64)",
            "ip_location": "ALTER TABLE request_logs ADD COLUMN ip_location VARCHAR(128)",
            "user_agent": "ALTER TABLE request_logs ADD COLUMN user_agent VARCHAR(512)",
            "client_name": "ALTER TABLE request_logs ADD COLUMN client_name VARCHAR(64)",
            # 会话聚合口径：last_latency_ms 为最近一次调用耗时（监控用，历史合并行为 NULL），
            # turn_count 为该日志聚合的调用次数。都是可空列（无默认值，避免全表重写），
            # 历史数据由 scripts/backfill_turn_count.py 分批回填；回填前统计按 turn_count=1 处理
            "last_latency_ms": "ALTER TABLE request_logs ADD COLUMN last_latency_ms INTEGER",
            "turn_count": "ALTER TABLE request_logs ADD COLUMN turn_count INTEGER",
            # 上游错误详情（JSON）：端点上、rpc 状态码、原始报文等，供「记录审计」排查
            "error_detail": "ALTER TABLE request_logs ADD COLUMN error_detail TEXT",
        }.items():
            if column not in log_columns:
                connection.execute(text(statement))
        # API 调用没有浏览器语境，早期误加的浏览器字段直接移除
        for dropped in ("client_device", "client_browser", "referrer"):
            if dropped in log_columns:
                connection.execute(text(f"ALTER TABLE request_logs DROP COLUMN {dropped}"))
        # 请求时记录的模型解析链；历史数据为空（详情页回退展示上游模型名）
        if "requested_model" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN requested_model VARCHAR(128)"))
        if "model_alias" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN model_alias VARCHAR(128)"))
        if "model_public_id" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN model_public_id VARCHAR(256)"))
        connection.execute(
            text("CREATE INDEX IF NOT EXISTS ix_request_logs_updated_at ON request_logs (updated_at)")
        )
        # 列表与统计的真实筛选/排序组合；缺少这些索引时 status 过滤会退化成全表扫描
        connection.execute(
            text("CREATE INDEX IF NOT EXISTS ix_request_logs_status_created_at ON request_logs (status, created_at)")
        )
        connection.execute(
            text("CREATE INDEX IF NOT EXISTS ix_request_logs_model ON request_logs (model)")
        )
        # /api/admin/keys 的用量汇总按 api_key_id 过滤后要读 created_at 与 total_tokens
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_request_logs_api_key_usage "
                "ON request_logs (api_key_id, created_at, total_tokens)"
            )
        )
        # 会话续写：同一账号、Key、协议、session，且只在当天内找最新一条
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_request_logs_session_continuation "
                "ON request_logs (account_id, api_key_id, protocol, session_key, created_at, id)"
            )
        )
        # 消息数/轮次统计只需要 log_id + role，避免回表读取 content_json
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_request_log_messages_log_role_seq "
                "ON request_log_messages (log_id, role, seq)"
            )
        )
        connection.execute(
            text("CREATE INDEX IF NOT EXISTS ix_skills_updated_at ON skills (updated_at, id)")
        )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_content_audit_findings_category "
                "ON content_audit_findings (category)"
            )
        )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_content_audit_findings_severity "
                "ON content_audit_findings (severity)"
            )
        )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_benchmark_results_speed "
                "ON benchmark_results (ok, output_tokens_per_second)"
            )
        )
        connection.execute(
            text("UPDATE request_logs SET updated_at = created_at WHERE updated_at IS NULL")
        )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_content_audit_findings_api_key_id "
                "ON content_audit_findings (api_key_id)"
            )
        )
        if "reasoning_json" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN reasoning_json TEXT"))
        if "request_headers" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN request_headers TEXT"))
        if "account_source" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN account_source VARCHAR(16) DEFAULT 'upstream' NOT NULL"))
            connection.execute(
                text(
                    "UPDATE request_logs SET account_source = COALESCE("
                    "(SELECT source FROM upstream_accounts WHERE upstream_accounts.id = request_logs.account_id), "
                    "'upstream')"
                )
            )
        benchmark_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(benchmark_results)"))}
        if benchmark_columns and "timeout" not in benchmark_columns:
            connection.execute(text("ALTER TABLE benchmark_results ADD COLUMN timeout BOOLEAN DEFAULT 0 NOT NULL"))
        benchmark_run_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(benchmark_runs)"))}
        if benchmark_run_columns:
            if "group_id" not in benchmark_run_columns:
                connection.execute(text("ALTER TABLE benchmark_runs ADD COLUMN group_id INTEGER"))
            if "group_name" not in benchmark_run_columns:
                connection.execute(text("ALTER TABLE benchmark_runs ADD COLUMN group_name VARCHAR(128)"))
            connection.execute(
                text("CREATE INDEX IF NOT EXISTS ix_benchmark_runs_group_id ON benchmark_runs (group_id)")
            )
        connection.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_benchmark_groups_name ON benchmark_groups (name COLLATE NOCASE)")
        )
        admin_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(admins)"))}
        if "token_version" not in admin_columns:
            connection.execute(text("ALTER TABLE admins ADD COLUMN token_version INTEGER DEFAULT 0 NOT NULL"))
        log_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(request_logs)"))}
        if log_columns and "api_key_name" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN api_key_name VARCHAR(128)"))
            connection.execute(
                text(
                    "UPDATE request_logs SET api_key_name = "
                    "(SELECT name FROM api_keys WHERE api_keys.id = request_logs.api_key_id) "
                    "WHERE api_key_name IS NULL"
                )
            )
        if log_columns and "account_name" not in log_columns:
            connection.execute(text("ALTER TABLE request_logs ADD COLUMN account_name VARCHAR(128)"))
            connection.execute(
                text(
                    "UPDATE request_logs SET account_name = "
                    "(SELECT name FROM upstream_accounts WHERE upstream_accounts.id = request_logs.account_id) "
                    "WHERE account_name IS NULL"
                )
            )
        skill_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(skills)"))}
        if skill_columns and "category" in skill_columns:
            connection.execute(text("UPDATE skills SET category = substr(category, 1, 64) WHERE length(category) > 64"))
        _ensure_site_diagram_columns(connection)
        _ensure_douyin_columns(connection)
        _ensure_douyin_job_columns(connection)
        _ensure_mcp_call_log_columns(connection)
        _ensure_info_item_ai_columns(connection)
        _ensure_info_source_columns(connection)
        _ensure_generation_columns(connection)
        _ensure_mcp_key_capability_columns(connection)
        _ensure_info_public_session_columns(connection)
        _ensure_public_gate_scope(connection)
        _ensure_offline_download_columns(connection)
        _ensure_api_key_accounts(connection)
        _backfill_account_model_prefixes(connection)
        _ensure_admin_role_columns(connection)
        _ensure_assistant_columns(connection)


def _ensure_assistant_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """assistant_settings / assistant_conversations 增量列（幂等）。"""
    settings_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(assistant_settings)"))}
    if settings_columns:
        for column, statement in {
            "allow_external_mcp": "ALTER TABLE assistant_settings ADD COLUMN allow_external_mcp BOOLEAN DEFAULT 1 NOT NULL",
            "external_mcp_allowlist_json": "ALTER TABLE assistant_settings ADD COLUMN external_mcp_allowlist_json TEXT DEFAULT '[]' NOT NULL",
            "allow_deepseek_web": "ALTER TABLE assistant_settings ADD COLUMN allow_deepseek_web BOOLEAN DEFAULT 0 NOT NULL",
            "allow_deepseek_media": "ALTER TABLE assistant_settings ADD COLUMN allow_deepseek_media BOOLEAN DEFAULT 0 NOT NULL",
            "allow_sandbox": "ALTER TABLE assistant_settings ADD COLUMN allow_sandbox BOOLEAN DEFAULT 0 NOT NULL",
            "sandbox_allow_network": "ALTER TABLE assistant_settings ADD COLUMN sandbox_allow_network BOOLEAN DEFAULT 0 NOT NULL",
            "sandbox_require_approval": "ALTER TABLE assistant_settings ADD COLUMN sandbox_require_approval BOOLEAN DEFAULT 0 NOT NULL",
            "default_execution_mode": "ALTER TABLE assistant_settings ADD COLUMN default_execution_mode VARCHAR(16) DEFAULT 'approval' NOT NULL",
            "model_presets_json": "ALTER TABLE assistant_settings ADD COLUMN model_presets_json TEXT DEFAULT '[]' NOT NULL",
        }.items():
            if column not in settings_columns:
                connection.execute(text(statement))
    conv_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(assistant_conversations)"))}
    if conv_columns:
        if "override_account_id" not in conv_columns:
            connection.execute(text("ALTER TABLE assistant_conversations ADD COLUMN override_account_id INTEGER"))
        if "override_model" not in conv_columns:
            connection.execute(
                text("ALTER TABLE assistant_conversations ADD COLUMN override_model VARCHAR(256) DEFAULT '' NOT NULL")
            )
        if "execution_mode" not in conv_columns:
            connection.execute(
                text("ALTER TABLE assistant_conversations ADD COLUMN execution_mode VARCHAR(16) DEFAULT '' NOT NULL")
            )
        if "enabled_skills_json" not in conv_columns:
            connection.execute(
                text("ALTER TABLE assistant_conversations ADD COLUMN enabled_skills_json TEXT DEFAULT '[]' NOT NULL")
            )
        if "context_summary" not in conv_columns:
            connection.execute(
                text("ALTER TABLE assistant_conversations ADD COLUMN context_summary TEXT DEFAULT '' NOT NULL")
            )
        if "summary_until_message_id" not in conv_columns:
            connection.execute(
                text("ALTER TABLE assistant_conversations ADD COLUMN summary_until_message_id INTEGER DEFAULT 0 NOT NULL")
            )


def _ensure_admin_role_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """admins 增量列：角色外键与启用开关（角色表由 create_all 建）。"""
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(admins)"))}
    if not columns:
        return
    if "role_id" not in columns:
        connection.execute(text("ALTER TABLE admins ADD COLUMN role_id INTEGER"))
    if "is_enabled" not in columns:
        connection.execute(
            text("ALTER TABLE admins ADD COLUMN is_enabled BOOLEAN DEFAULT 1 NOT NULL")
        )
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_admins_role_id ON admins (role_id)")
    )


def _seed_admin_roles(engine: Engine) -> None:
    """幂等：确保存在内置「管理员」角色，并把尚未绑定角色的账号归入其中。

    升级路径上必须成立，否则老库里的唯一账号会在权限模型落地后失去全部权限。
    """
    from app.permissions import ADMIN_ROLE_NAME, WILDCARD

    with engine.begin() as connection:
        row = connection.execute(
            text("SELECT id FROM roles WHERE builtin = 1 ORDER BY id LIMIT 1")
        ).first()
        if row is None:
            connection.execute(
                text(
                    "INSERT INTO roles (name, builtin, permissions_json, created_at, updated_at) "
                    "VALUES (:name, 1, :permissions, :now, :now)"
                ),
                {"name": ADMIN_ROLE_NAME, "permissions": f'["{WILDCARD}"]', "now": utcnow()},
            )
            row = connection.execute(text("SELECT id FROM roles WHERE builtin = 1 ORDER BY id LIMIT 1")).first()
        if row is None:
            return
        role_id = row[0]
        connection.execute(
            text("UPDATE admins SET role_id = :role_id WHERE role_id IS NULL"),
            {"role_id": role_id},
        )


def _ensure_site_diagram_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """站点表增量列：origin 判别列与 diagram 版本元数据。"""
    site_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(sites)"))}
    if site_columns and "origin" not in site_columns:
        connection.execute(
            text("ALTER TABLE sites ADD COLUMN origin VARCHAR(16) DEFAULT 'upload' NOT NULL")
        )
    version_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(site_versions)"))}
    if version_columns:
        for column in ("diagram_type", "source_json", "quality"):
            if column not in version_columns:
                connection.execute(text(f"ALTER TABLE site_versions ADD COLUMN {column} TEXT"))
    if site_columns:
        connection.execute(
            text("CREATE INDEX IF NOT EXISTS ix_sites_origin_key_created ON sites (origin, mcp_key_id, created_at)")
        )


def _ensure_douyin_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """douyin_settings 增量列：TikHub 托管解析 API 配置。"""
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(douyin_settings)"))}
    if not columns:
        return
    if "tikhub_base_url" not in columns:
        connection.execute(
            text("ALTER TABLE douyin_settings ADD COLUMN tikhub_base_url VARCHAR(256) DEFAULT '' NOT NULL")
        )
    if "tikhub_api_key_encrypted" not in columns:
        connection.execute(text("ALTER TABLE douyin_settings ADD COLUMN tikhub_api_key_encrypted TEXT"))
    if "tikhub_updated_at" not in columns:
        connection.execute(text("ALTER TABLE douyin_settings ADD COLUMN tikhub_updated_at DATETIME"))


def _migrate_douyin_settings_to_tikhub(engine: Engine) -> None:
    """把旧 douyin_settings 的 TikHub 凭据幂等迁移到共享 tikhub_settings。

    仅当 tikhub_settings 不存在任何记录时执行。清除凭据时保留单例空记录，
    因此清除后重启不会被旧数据复活。旧表数据保留供回滚。
    """
    with engine.begin() as connection:
        tables = {
            row[0]
            for row in connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
        }
        if "douyin_settings" not in tables or "tikhub_settings" not in tables:
            return
        existing = connection.execute(text("SELECT 1 FROM tikhub_settings LIMIT 1")).first()
        if existing is not None:
            return
        legacy_columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(douyin_settings)"))
        }
        if not {"tikhub_base_url", "tikhub_api_key_encrypted"} <= legacy_columns:
            return
        legacy = connection.execute(
            text(
                "SELECT tikhub_base_url, tikhub_api_key_encrypted, tikhub_updated_at "
                "FROM douyin_settings WHERE id = 1"
            )
        ).first()
        if legacy is None:
            return
        base_url = (legacy[0] or "").strip()
        encrypted = legacy[1]
        if not base_url and not encrypted:
            return
        connection.execute(
            text(
                "INSERT INTO tikhub_settings (id, base_url, api_key_encrypted, updated_at) "
                "VALUES (1, :base_url, :encrypted, :updated_at)"
            ),
            {"base_url": base_url, "encrypted": encrypted, "updated_at": legacy[2]},
        )


def _migrate_generation_capabilities(engine: Engine) -> None:
    """把旧的 generation 能力授权拆成 image_gen / video_gen（幂等，只执行一次）。"""

    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS app_migrations "
                "(key VARCHAR(64) PRIMARY KEY, applied_at DATETIME)"
            )
        )
        done = connection.execute(
            text("SELECT 1 FROM app_migrations WHERE key = :key"),
            {"key": "generation_capability_split_v2"},
        ).first()
        if done is not None:
            return
        tables = {
            row[0]
            for row in connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
        }
        if "mcp_key_capabilities" in tables:
            rows = connection.execute(
                text(
                    "SELECT mcp_key_id, config_json FROM mcp_key_capabilities "
                    "WHERE capability_id = 'generation'"
                )
            ).fetchall()
            for key_id, config_json in rows:
                for capability_id in ("image_gen", "video_gen"):
                    connection.execute(
                        text(
                            "INSERT OR IGNORE INTO mcp_key_capabilities "
                            "(mcp_key_id, capability_id, config_json) "
                            "VALUES (:key_id, :capability_id, :config_json)"
                        ),
                        {
                            "key_id": key_id,
                            "capability_id": capability_id,
                            "config_json": config_json or "{}",
                        },
                    )
                connection.execute(
                    text(
                        "DELETE FROM mcp_key_capabilities "
                        "WHERE mcp_key_id = :key_id AND capability_id = 'generation'"
                    ),
                    {"key_id": key_id},
                )
        connection.execute(
            text("INSERT OR IGNORE INTO app_migrations (key, applied_at) VALUES (:key, :applied_at)"),
            {"key": "generation_capability_split_v2", "applied_at": utcnow()},
        )


def _migrate_info_poll_interval(engine: Engine) -> None:
    """一次性把资讯信源的采集间隔统一为 24 小时（86400 秒）。

    用 app_migrations 记录是否执行过，避免每次启动覆盖用户后续的调整。
    """
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS app_migrations "
                "(key VARCHAR(64) PRIMARY KEY, applied_at DATETIME)"
            )
        )
        done = connection.execute(
            text("SELECT 1 FROM app_migrations WHERE key = :key"),
            {"key": "info_poll_interval_24h"},
        ).first()
        if done is not None:
            return
        tables = {
            row[0]
            for row in connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
        }
        if "info_sources" in tables:
            connection.execute(
                text(
                    "UPDATE info_sources SET poll_interval_seconds = 86400 "
                    "WHERE poll_interval_seconds != 86400"
                )
            )
        connection.execute(
            text("INSERT INTO app_migrations (key, applied_at) VALUES (:key, datetime('now'))"),
            {"key": "info_poll_interval_24h"},
        )


def _ensure_douyin_job_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """douyin_jobs 增量列：下载进度字节数。"""
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(douyin_jobs)"))}
    if not columns:
        return
    if "downloaded_bytes" not in columns:
        connection.execute(
            text("ALTER TABLE douyin_jobs ADD COLUMN downloaded_bytes INTEGER DEFAULT 0 NOT NULL")
        )
    if "expected_bytes" not in columns:
        connection.execute(
            text("ALTER TABLE douyin_jobs ADD COLUMN expected_bytes INTEGER DEFAULT 0 NOT NULL")
        )
    if "cover_filename" not in columns:
        connection.execute(
            text("ALTER TABLE douyin_jobs ADD COLUMN cover_filename VARCHAR(128) DEFAULT '' NOT NULL")
        )
    if "cover_content_type" not in columns:
        connection.execute(
            text("ALTER TABLE douyin_jobs ADD COLUMN cover_content_type VARCHAR(128) DEFAULT '' NOT NULL")
        )


def _ensure_mcp_call_log_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """mcp_call_logs 增量列：详情字段。历史行为 NULL，界面按「未采集」处理。"""
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(mcp_call_logs)"))}
    if not columns:
        return
    additions = {
        "transport": "VARCHAR(16)",
        "http_status": "INTEGER",
        "error_type": "VARCHAR(64)",
        "request_body": "TEXT",
        "response_body": "TEXT",
        "request_headers": "TEXT",
        "client_ip": "VARCHAR(64)",
        "user_agent": "VARCHAR(512)",
        "client_name": "VARCHAR(64)",
    }
    for name, ddl in additions.items():
        if name not in columns:
            connection.execute(text(f"ALTER TABLE mcp_call_logs ADD COLUMN {name} {ddl}"))


def _ensure_generation_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """generation_assets 增量列：结果转存的重试计数。

    表由 create_all 首次创建，若早期版本已建表则缺 attempts 列，这里补齐。
    """
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(generation_assets)"))}
    if not columns:
        return
    if "attempts" not in columns:
        connection.execute(
            text("ALTER TABLE generation_assets ADD COLUMN attempts INTEGER DEFAULT 0 NOT NULL")
        )
    if "thumb_filename" not in columns:
        connection.execute(text("ALTER TABLE generation_assets ADD COLUMN thumb_filename VARCHAR(256)"))
    # 转存/缩略图补全循环按 role + status 取待处理资产，避免高频全表扫描
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_generation_assets_role_status_created "
            "ON generation_assets (role, status, created_at)"
        )
    )
    task_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(generation_tasks)"))}
    if task_columns:
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_generation_tasks_status_updated_at "
                "ON generation_tasks (status, updated_at)"
            )
        )
    if task_columns and "mcp_key_id" not in task_columns:
        connection.execute(text("ALTER TABLE generation_tasks ADD COLUMN mcp_key_id INTEGER"))
        connection.execute(
            text("CREATE INDEX IF NOT EXISTS ix_generation_tasks_mcp_key_id ON generation_tasks (mcp_key_id)")
        )


def _ensure_mcp_key_capability_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """mcp_key_capabilities 增量列：按 Key 的能力专属配置。"""
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(mcp_key_capabilities)"))}
    if not columns:
        return
    if "config_json" not in columns:
        connection.execute(text("ALTER TABLE mcp_key_capabilities ADD COLUMN config_json TEXT DEFAULT '{}' NOT NULL"))


def _ensure_info_item_ai_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """info_items 增量列：AI 判定结果与精选标记。"""
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(info_items)"))}
    if not columns:
        return
    statements = {
        "ai_status": "ALTER TABLE info_items ADD COLUMN ai_status VARCHAR(16) DEFAULT 'pending' NOT NULL",
        "ai_label": "ALTER TABLE info_items ADD COLUMN ai_label VARCHAR(32) DEFAULT '' NOT NULL",
        "ai_score": "ALTER TABLE info_items ADD COLUMN ai_score INTEGER",
        "ai_reason": "ALTER TABLE info_items ADD COLUMN ai_reason TEXT DEFAULT '' NOT NULL",
        "ai_tags_json": "ALTER TABLE info_items ADD COLUMN ai_tags_json TEXT",
        "ai_model": "ALTER TABLE info_items ADD COLUMN ai_model VARCHAR(128) DEFAULT '' NOT NULL",
        "ai_error": "ALTER TABLE info_items ADD COLUMN ai_error TEXT DEFAULT '' NOT NULL",
        "ai_attempts": "ALTER TABLE info_items ADD COLUMN ai_attempts INTEGER DEFAULT 0 NOT NULL",
        "ai_scored_at": "ALTER TABLE info_items ADD COLUMN ai_scored_at DATETIME",
        "is_featured": "ALTER TABLE info_items ADD COLUMN is_featured BOOLEAN DEFAULT 0 NOT NULL",
        "ai_featured_manual": "ALTER TABLE info_items ADD COLUMN ai_featured_manual BOOLEAN DEFAULT 0 NOT NULL",
        "ai_hidden_manual": "ALTER TABLE info_items ADD COLUMN ai_hidden_manual BOOLEAN DEFAULT 0 NOT NULL",
        "content_status": "ALTER TABLE info_items ADD COLUMN content_status VARCHAR(16) DEFAULT '' NOT NULL",
        "content_attempts": "ALTER TABLE info_items ADD COLUMN content_attempts INTEGER DEFAULT 0 NOT NULL",
        "content_html": "ALTER TABLE info_items ADD COLUMN content_html TEXT",
    }
    for column, statement in statements.items():
        if column not in columns:
            connection.execute(text(statement))
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_info_items_ai_status ON info_items (ai_status)")
    )
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_info_items_is_featured ON info_items (is_featured)")
    )


def _ensure_info_source_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """info_sources 增量列：反向补缺口的中断续传游标。"""
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(info_sources)"))}
    if not columns:
        return
    if "sync_cursor" not in columns:
        connection.execute(
            text("ALTER TABLE info_sources ADD COLUMN sync_cursor VARCHAR(64)")
        )


def _ensure_info_public_session_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """info_public_sessions 增量列：解锁口令指纹。"""
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(info_public_sessions)"))}
    if not columns:
        return
    if "password_fingerprint" not in columns:
        connection.execute(
            text(
                "ALTER TABLE info_public_sessions "
                "ADD COLUMN password_fingerprint VARCHAR(16) DEFAULT '' NOT NULL"
            )
        )


def _ensure_public_gate_scope(connection) -> None:  # type: ignore[no-untyped-def]
    """门禁按 scope 拆分：settings 与 sessions 增量 scope 列，并去重后建唯一索引。"""
    settings_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(info_public_settings)"))}
    if settings_columns:
        if "scope" not in settings_columns:
            connection.execute(
                text("ALTER TABLE info_public_settings ADD COLUMN scope VARCHAR(32) DEFAULT 'info' NOT NULL")
            )
            connection.execute(
                text("UPDATE info_public_settings SET scope = 'info' WHERE scope IS NULL OR scope = ''")
            )
        # 历史库可能存在重复行（并发首次访问各插一条）：保留「有口令 > 已启用 > 版本高 > id 大」的一条
        connection.execute(
            text(
                """
                DELETE FROM info_public_settings WHERE id IN (
                    SELECT id FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY scope
                                   ORDER BY (password_hash != '') DESC, enabled DESC, token_version DESC, id DESC
                               ) AS rn
                        FROM info_public_settings
                    ) WHERE rn > 1
                )
                """
            )
        )
        connection.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_info_public_settings_scope ON info_public_settings (scope)")
        )
    session_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(info_public_sessions)"))}
    if session_columns:
        if "scope" not in session_columns:
            connection.execute(
                text("ALTER TABLE info_public_sessions ADD COLUMN scope VARCHAR(32) DEFAULT 'info' NOT NULL")
            )
        connection.execute(
            text("CREATE INDEX IF NOT EXISTS ix_info_public_sessions_scope ON info_public_sessions (scope)")
        )


def _ensure_offline_download_columns(connection) -> None:  # type: ignore[no-untyped-def]
    """offline_downloads 增量列：描述/图标，以及异步缓存进度。"""
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(offline_downloads)"))}
    if not columns:
        return
    if "description" not in columns:
        connection.execute(text("ALTER TABLE offline_downloads ADD COLUMN description TEXT DEFAULT '' NOT NULL"))
    if "icon_url" not in columns:
        connection.execute(text("ALTER TABLE offline_downloads ADD COLUMN icon_url VARCHAR(512) DEFAULT '' NOT NULL"))
    if "icon_file" not in columns:
        connection.execute(text("ALTER TABLE offline_downloads ADD COLUMN icon_file VARCHAR(255) DEFAULT '' NOT NULL"))
    async_columns = {
        "status": "ALTER TABLE offline_downloads ADD COLUMN status VARCHAR(16) DEFAULT 'ready' NOT NULL",
        "stage": "ALTER TABLE offline_downloads ADD COLUMN stage VARCHAR(16) DEFAULT 'done' NOT NULL",
        "percent": "ALTER TABLE offline_downloads ADD COLUMN percent INTEGER DEFAULT 100 NOT NULL",
        "message": "ALTER TABLE offline_downloads ADD COLUMN message VARCHAR(256) DEFAULT '' NOT NULL",
        "error_message": "ALTER TABLE offline_downloads ADD COLUMN error_message TEXT",
        "bytes_downloaded": "ALTER TABLE offline_downloads ADD COLUMN bytes_downloaded INTEGER DEFAULT 0 NOT NULL",
        "expected_bytes": "ALTER TABLE offline_downloads ADD COLUMN expected_bytes INTEGER DEFAULT 0 NOT NULL",
        "attempts": "ALTER TABLE offline_downloads ADD COLUMN attempts INTEGER DEFAULT 0 NOT NULL",
        "request_json": "ALTER TABLE offline_downloads ADD COLUMN request_json TEXT DEFAULT '{}' NOT NULL",
        "updated_at": "ALTER TABLE offline_downloads ADD COLUMN updated_at DATETIME",
    }
    for column, statement in async_columns.items():
        if column not in columns:
            connection.execute(text(statement))
    connection.execute(
        text("UPDATE offline_downloads SET updated_at = created_at WHERE updated_at IS NULL")
    )
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_offline_downloads_status ON offline_downloads (status)")
    )


def _ensure_api_key_accounts(connection) -> None:  # type: ignore[no-untyped-def]
    connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS api_key_accounts (
                id INTEGER NOT NULL PRIMARY KEY,
                api_key_id INTEGER NOT NULL,
                account_id INTEGER NOT NULL,
                sort_order INTEGER NOT NULL,
                FOREIGN KEY(api_key_id) REFERENCES api_keys (id) ON DELETE CASCADE,
                FOREIGN KEY(account_id) REFERENCES upstream_accounts (id),
                UNIQUE (api_key_id, account_id)
            )
            """
        )
    )
    connection.execute(text("CREATE INDEX IF NOT EXISTS ix_api_key_accounts_api_key_id ON api_key_accounts (api_key_id)"))
    connection.execute(text("CREATE INDEX IF NOT EXISTS ix_api_key_accounts_account_id ON api_key_accounts (account_id)"))
    migrate_legacy_api_key_accounts(connection)


def migrate_legacy_api_key_accounts(connection) -> list[dict[str, object]]:  # type: ignore[no-untyped-def]
    """将旧 api_keys.account_id 转为有序的 api_key_accounts 关联。"""
    tables = {
        row[0]
        for row in connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
    }
    if "api_keys" not in tables:
        return []
    pending = connection.execute(
        text(
            """
            SELECT api_keys.id AS key_id, api_keys.name AS key_name,
                   api_keys.account_id AS account_id, upstream_accounts.name AS account_name
            FROM api_keys
            LEFT JOIN upstream_accounts ON upstream_accounts.id = api_keys.account_id
            WHERE api_keys.account_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM api_key_accounts
                  WHERE api_key_accounts.api_key_id = api_keys.id
                    AND api_key_accounts.account_id = api_keys.account_id
              )
            """
        )
    ).mappings().all()
    connection.execute(
        text(
            """
            INSERT INTO api_key_accounts (api_key_id, account_id, sort_order)
            SELECT api_keys.id, api_keys.account_id, 0
            FROM api_keys
            WHERE api_keys.account_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM api_key_accounts
                  WHERE api_key_accounts.api_key_id = api_keys.id
                    AND api_key_accounts.account_id = api_keys.account_id
              )
            """
        )
    )
    return [dict(row) for row in pending]


def _backfill_account_model_prefixes(connection) -> None:  # type: ignore[no-untyped-def]
    from app.services.key_models import default_model_prefix

    tables = {
        row[0]
        for row in connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
    }
    if "upstream_accounts" not in tables:
        return
    rows = connection.execute(text("SELECT id, name, model_prefix FROM upstream_accounts")).all()
    for account_id, name, prefix in rows:
        if str(prefix or "").strip():
            continue
        connection.execute(
            text("UPDATE upstream_accounts SET model_prefix = :prefix WHERE id = :id"),
            {"prefix": default_model_prefix(str(name or ""), int(account_id)), "id": account_id},
        )


def _api_keys_account_id_not_null(engine: Engine) -> bool:
    with engine.connect() as connection:
        columns = list(connection.execute(text("PRAGMA table_info(api_keys)")))
        for row in columns:
            if row[1] == "account_id":
                return bool(row[3])
    return False


def _info_items_source_id_not_null(engine: Engine) -> bool:
    with engine.begin() as connection:
        columns = list(connection.execute(text("PRAGMA table_info(info_items)")))
    source = next((row for row in columns if row[1] == "source_id"), None)
    return bool(source and source[3])


def _ensure_info_items_source_nullable(engine: Engine) -> None:
    """把 info_items.source_id 改成可空（删渠道默认保留内容，DB 侧 SET NULL）。

    SQLite 不能直接改列约束，沿用 `_ensure_api_keys_account_id_nullable` 的重建表做法。
    只在检测到旧的 NOT NULL 结构时才执行，全新库由 create_all 直接建出正确结构。
    """
    if not _info_items_source_id_not_null(engine):
        return
    raw_connection = engine.raw_connection()
    try:
        cursor = raw_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("BEGIN")
        cursor.execute(
            """
            CREATE TABLE info_items_new (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                source_id VARCHAR(36),
                external_id VARCHAR(64) NOT NULL,
                kind VARCHAR(16) NOT NULL,
                text TEXT NOT NULL,
                excerpt VARCHAR(512) NOT NULL,
                permalink VARCHAR(512) NOT NULL,
                author_name VARCHAR(128) NOT NULL,
                source_type VARCHAR(16) NOT NULL,
                published_at DATETIME,
                views INTEGER,
                views_text VARCHAR(16),
                reactions_total INTEGER,
                reactions_json TEXT,
                is_forwarded BOOLEAN NOT NULL,
                link_preview_json TEXT,
                media_count INTEGER NOT NULL,
                cover_media_id VARCHAR(36),
                cover_seed INTEGER NOT NULL,
                status VARCHAR(16) NOT NULL,
                is_favorite BOOLEAN NOT NULL,
                is_hidden BOOLEAN NOT NULL,
                collected_at DATETIME NOT NULL,
                created_at DATETIME NOT NULL,
                FOREIGN KEY(source_id) REFERENCES info_sources (id) ON DELETE SET NULL,
                UNIQUE (source_id, external_id)
            )
            """
        )
        cursor.execute(
            """
            INSERT INTO info_items_new (
                id, source_id, external_id, kind, text, excerpt, permalink, author_name, source_type,
                published_at, views, views_text, reactions_total, reactions_json, is_forwarded,
                link_preview_json, media_count, cover_media_id, cover_seed, status, is_favorite,
                is_hidden, collected_at, created_at
            )
            SELECT
                id, source_id, external_id, kind, text, excerpt, permalink, author_name, source_type,
                published_at, views, views_text, reactions_total, reactions_json, is_forwarded,
                link_preview_json, media_count, cover_media_id, cover_seed, status, is_favorite,
                is_hidden, collected_at, created_at
            FROM info_items
            """
        )
        cursor.execute("DROP TABLE info_items")
        cursor.execute("ALTER TABLE info_items_new RENAME TO info_items")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_info_items_source_id ON info_items (source_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_info_items_kind ON info_items (kind)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_info_items_published_at ON info_items (published_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_info_items_is_favorite ON info_items (is_favorite)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_info_items_is_hidden ON info_items (is_hidden)")
        cursor.execute("COMMIT")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
    except Exception:
        with contextlib.suppress(Exception):
            raw_connection.rollback()
        raise
    finally:
        raw_connection.close()


def _ensure_api_keys_account_id_nullable(engine: Engine) -> None:
    if not _api_keys_account_id_not_null(engine):
        return
    raw_connection = engine.raw_connection()
    try:
        cursor = raw_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("BEGIN")
        cursor.execute(
            """
            CREATE TABLE api_keys_new (
                id INTEGER NOT NULL PRIMARY KEY,
                name VARCHAR(128) NOT NULL,
                key_hash VARCHAR(64) NOT NULL,
                key_encrypted TEXT NOT NULL,
                key_prefix VARCHAR(32) NOT NULL,
                account_id INTEGER,
                status VARCHAR(16) NOT NULL,
                created_at DATETIME NOT NULL,
                last_used_at DATETIME,
                FOREIGN KEY(account_id) REFERENCES upstream_accounts (id),
                UNIQUE (key_hash)
            )
            """
        )
        cursor.execute(
            """
            INSERT INTO api_keys_new (
                id, name, key_hash, key_encrypted, key_prefix, account_id, status, created_at, last_used_at
            )
            SELECT
                id, name, key_hash, key_encrypted, key_prefix, account_id, status, created_at, last_used_at
            FROM api_keys
            """
        )
        cursor.execute("DROP TABLE api_keys")
        cursor.execute("ALTER TABLE api_keys_new RENAME TO api_keys")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_api_keys_key_hash ON api_keys (key_hash)")
        cursor.execute("COMMIT")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
    except Exception:
        with contextlib.suppress(Exception):
            raw_connection.rollback()
        raise
    finally:
        raw_connection.close()


def _request_logs_have_parent_fks(engine: Engine) -> bool:
    with engine.connect() as connection:
        fks = list(connection.execute(text("PRAGMA foreign_key_list(request_logs)")))
        return any(row[2] in {"api_keys", "upstream_accounts"} for row in fks)


def _ensure_request_logs_have_no_parent_fks(engine: Engine) -> None:
    if not _request_logs_have_parent_fks(engine):
        return
    raw_connection = engine.raw_connection()
    try:
        cursor = raw_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("BEGIN")
        cursor.execute(
            """
            CREATE TABLE request_logs_new (
                id INTEGER NOT NULL PRIMARY KEY,
                account_id INTEGER NOT NULL,
                account_name VARCHAR(128),
                account_source VARCHAR(16) NOT NULL,
                api_key_id INTEGER,
                api_key_name VARCHAR(128),
                protocol VARCHAR(32) NOT NULL,
                model VARCHAR(128),
                stream BOOLEAN NOT NULL,
                status VARCHAR(16) NOT NULL,
                http_status INTEGER NOT NULL,
                error_message TEXT,
                error_detail TEXT,
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                total_tokens INTEGER,
                latency_ms INTEGER NOT NULL,
                request_body TEXT,
                response_body TEXT,
                session_key VARCHAR(128),
                reasoning_json TEXT,
                request_headers TEXT,
                created_at DATETIME NOT NULL,
                updated_at DATETIME
            )
            """
        )
        cursor.execute(
            """
            INSERT INTO request_logs_new (
                id, account_id, account_name, account_source, api_key_id, api_key_name, protocol, model, stream, status,
                http_status, error_message, error_detail, prompt_tokens, completion_tokens, total_tokens,
                latency_ms, request_body, response_body, session_key, reasoning_json, request_headers,
                created_at, updated_at
            )
            SELECT
                request_logs.id,
                request_logs.account_id,
                COALESCE(request_logs.account_name, upstream_accounts.name),
                COALESCE(request_logs.account_source, upstream_accounts.source, 'upstream'),
                request_logs.api_key_id,
                COALESCE(request_logs.api_key_name, api_keys.name),
                request_logs.protocol,
                request_logs.model,
                request_logs.stream,
                request_logs.status,
                request_logs.http_status,
                request_logs.error_message,
                request_logs.error_detail,
                request_logs.prompt_tokens,
                request_logs.completion_tokens,
                request_logs.total_tokens,
                request_logs.latency_ms,
                request_logs.request_body,
                request_logs.response_body,
                request_logs.session_key,
                request_logs.reasoning_json,
                request_logs.request_headers,
                request_logs.created_at,
                request_logs.updated_at
            FROM request_logs
            LEFT JOIN api_keys ON api_keys.id = request_logs.api_key_id
            LEFT JOIN upstream_accounts ON upstream_accounts.id = request_logs.account_id
            """
        )
        cursor.execute("DROP TABLE request_logs")
        cursor.execute("ALTER TABLE request_logs_new RENAME TO request_logs")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_request_logs_account_id ON request_logs (account_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_request_logs_api_key_id ON request_logs (api_key_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_request_logs_created_at ON request_logs (created_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_request_logs_session_key ON request_logs (session_key)")
        cursor.execute("COMMIT")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
    except Exception:
        with contextlib.suppress(Exception):
            raw_connection.rollback()
        raise
    finally:
        raw_connection.close()


def reset_db_runtime() -> None:
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None


def get_db() -> Generator[Session, None, None]:
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
