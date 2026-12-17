# Antigravity 用量采集技术方案

Feature Name: 2026-12-17-antigravity-usage-ingest
Updated: 2026-12-17

## Description

采集端读取本机 Antigravity 会话日志 `transcript.jsonl`，按 `(对话ID, 上海自然日, 模型)` 聚合成用量桶并通过采集令牌上报。服务端按 `external_id` 唯一索引幂等 upsert 到 `request_logs`，提交后重算受影响的历史日聚合与概览快照。导入记录挂在绑定的 Antigravity 上游账号下，但协议记为 `antigravity`，不参与延迟统计。

## Architecture

```mermaid
graph LR
    A["Antigravity 客户端<br/>transcript.jsonl"] --> B["本地采集脚本<br/>scripts/antigravity_usage_collector.py"]
    B -->|"POST /api/usage/ingest<br/>Bearer agy-..."| C["公开接收路由<br/>routers/usage_ingest.py"]
    C --> D["usage_ingest.ingest<br/>校验 / 幂等 upsert"]
    D --> E[("request_logs<br/>external_id 唯一索引")]
    D --> F["dashboard_stats.recompute_days<br/>历史日聚合 + 快照"]
    G["账号详情页 UsageIngestCard"] --> H["管理接口<br/>routers/admin_usage_ingest.py"]
    H --> I[("usage_ingest_sources<br/>绑定账号 + 令牌哈希")]
    C --> I
    J["计划任务 / Hook"] --> B
```

## Components

### 数据模型与迁移

- `RequestLog` 新增 `external_id`（唯一索引 `ix_request_logs_external_id`）与 `cache_read_tokens`。
- 新表 `usage_ingest_sources`：`account_id` FK CASCADE、`name`、`token_hash`、`token_prefix`、`enabled`、最后上报时间/IP/版本/行数与创建时间。
- 迁移 `_ensure_usage_ingest_columns` 放在 `_ensure_request_logs_have_no_parent_fks` 之后，保证旧库重建表后补列与索引；新库由 `create_all` 建表。

### 令牌与权限

- 创建时生成 `agy-` + `secrets.token_urlsafe(32)`，仅响应返回一次；库中保存 `crypto.hash_api_key` 哈希与 `crypto.key_prefix` 前缀。
- 管理接口：`GET/POST /api/admin/accounts/{account_id}/usage-sources`、`PATCH/DELETE .../{source_id}`、`GET /api/admin/accounts/{account_id}/usage-summary`。POST/PATCH/DELETE 在 `permission_guard.ROUTE_OVERRIDES` 登记为 `accounts:update`。
- 公开接口用独立 `LoginGate(max_failures=10, window_seconds=900, lockout_seconds=900)`，按 IP 计数；401 表示令牌缺失/无效/停用，403 表示绑定账号不可用/非 Antigravity。

### 上报校验与幂等

- 行校验失败进入 `rejected` 列表，不影响同批其它行；请求级非法 JSON/结构返回 422，行数 > 2000 或体积 > 5 MB 返回 413。
- `external_id` 必须以 `agy:` 开头且 ≤200 字符；数值非负且 ≤1e9；时间可解析且不晚于当前时间 10 分钟；`first_at <= last_at`。
- 已有行若 `account_id` 不同则拒绝；字段未变化计入 `unchanged`；变化才更新 token/turn_count/时间并计入受影响的上海自然日；插入触发唯一索引冲突时回滚重试一次更新。
- Token 口径与其他模型对齐：`prompt_tokens = input_tokens + cache_read_tokens`，`total_tokens = prompt_tokens + output_tokens`；`cache_read_tokens` 单独保存用于明细展示。旧导入行通过 `app_migrations` 一次性迁移补齐并重算日聚合。
- 提交后更新 `last_seen_at/last_ip/last_client_version/last_batch_rows`，调用 `dashboard_stats.recompute_days`（失败只记日志）。

### 统计口径

- `_LATENCY_EXPR` 对 `protocol == "antigravity"` 返回 `NULL`，使导入行不进入延迟均值、P95 与直方图。
- `recompute_days(db, days)` 对今天以前受影响的日期在 `STATS_SCAN_LOCK` 内重算并写入日聚合，随后刷新 7/14/30/90 天快照；今天由常规任务处理。

### 采集端与安装脚本

- `scripts/antigravity_usage_collector.py` 仅标准库：读取 `brain/*/.system_generated/logs/transcript.jsonl`，坏行/缺字段跳过，`CHECKPOINT` 无模型记 `antigravity-checkpoint`，时间转固定 UTC+8 分日。
- 状态文件按对话保存 `size`/`mtime`/`sent`；仅上报变化桶；500 行一批、指数退避重试 3 次、全部成功后临时文件 + `os.replace` 原子写；`state.json.lock` 单实例锁（10 分钟陈旧清理）。
- 安装脚本 `scripts/install-antigravity-collector.ps1`（UTF-8 BOM）：检测 Python 3.9+、下载/复制采集脚本、写 `config.json`、ping 自检、首轮 `--full`、注册 `AgyUsageCollector` 计划任务（登录触发 + 每 N 分钟，`pythonw.exe`）；`-Uninstall` 清理任务与目录。
- 下载路由 `/downloads/install-antigravity-collector.ps1` 与 `/downloads/antigravity-usage-collector.py` 暴露脚本文件。

### 前端

- `lib/api.ts` 新增 `UsageSource` / `UsageSourceCreated` / `UsageSummary` 类型与管理 API 方法；`LogItem` 增加 `cache_read_tokens` 与 `external`。
- 账号详情页 Antigravity 账号用 `UsageIngestCard` 展示近 7/30 天汇总、按模型列表、采集端列表、新建令牌弹窗（一次性令牌 + 一键安装/手动运行命令 + 复制）。
- 请求日志页新增 Antigravity 协议筛选、URL 初始筛选、导入 Badge、缓存命中 tooltip、导入行延迟显示 `—`；`logView.buildExecutionSteps` 为 Antigravity 返回三步链路；日志详情页显示无对话内容提示。

## Testing

- `backend/tests/test_usage_ingest.py`：令牌创建与哈希、非 Antigravity 400、401/403、幂等插入/更新/未变、字段校验、413、跨账号拒绝、历史日聚合与延迟排除、用量汇总、账号删除清理、权限。
- `backend/tests/test_collector.py`：分桶（坏行/缺字段/CHECKPOINT/跨上海日）、dry-run、增量状态、`--full`、重试退避。
- `tests/test_permissions.py`、前端 `npm run build` 与针对性 eslint。
