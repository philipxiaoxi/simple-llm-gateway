# Antigravity 用量采集接入方案（剩余工作）

> 状态：调研已完成，**尚未改动任何代码**。本文是可直接照做的实施清单。
> 目标：把只能在 Antigravity 客户端里消耗的「Google AI Pro / Ultra」订阅额度的调用次数与 Token，导入本站请求日志，与网关自身流量合并统计。

---

## 0. 已确认的事实（调研结论）

### 0.1 数据来源：Antigravity 本地会话日志
- 路径：`%USERPROFILE%\.gemini\antigravity\brain\<对话ID>\.system_generated\logs\transcript.jsonl`
  （本机为 `I:\Users\xiaoxi\.gemini\antigravity\brain\...`）。每个对话（含子代理）一个目录，目录名即对话 UUID。
- 每行一个 JSON 步骤。**带 `input_tokens` 字段的行就是一次模型调用**，已观察到两种：
  - `source=MODEL, type=PLANNER_RESPONSE, status=DONE`：带 `model`（如 `gemini-4-neon-high`、`claude-opus-5-5-medium`、`gemini-4-hydrogen-tiered-high`）
  - `source=SYSTEM, type=CHECKPOINT, status=DONE`：上下文压缩，**没有 `model` 字段**（记为 `antigravity-checkpoint`）
- 字段：`step_index`、`created_at`（UTC，`Z` 结尾）、`model`、`input_tokens`、`cache_read_tokens`、`output_tokens`。
- 本机现有量级：7 个对话、约 880 次调用、输入 471 万、缓存读取 1.39 亿、输出 118 万。
- 注意：该格式非公开约定，解析需容错（缺字段跳过、坏行跳过）；同目录还有 `transcript_full.jsonl`，**只读 `transcript.jsonl`**。

### 0.2 本站现状（关键代码位置）
| 关注点 | 位置 | 结论 |
|---|---|---|
| Antigravity 账号 | `backend/app/providers/antigravity.py`，`PROVIDER_ID = "antigravity"`（`services/gemini_oauth.py:28`） | `quota_only=True`，只挡转发/探测/拉模型，**统计不过滤**，可直接挂日志 |
| 请求日志表 | `backend/app/models.py` `RequestLog`（L312-358） | `account_id` 必填；有 `turn_count`、`session_key`、`client_name`、token 三列 |
| 迁移方式 | `backend/app/db.py` `init_db()` + `PRAGMA table_info` 后 `ALTER TABLE` | 无 Alembic，手写补列 |
| 旧库重建 | `db.py` `_ensure_request_logs_have_no_parent_fks`（L1146） | 会按固定列重建表 → 新列迁移必须放在它**之后**执行 |
| 统计 | `backend/app/services/dashboard_stats.py` | 按 `created_at` 上海自然日聚合到 `request_log_daily_stats`；脏日判定靠 `updated_at >= watermark`；今天总是重算；Token 口径 `coalesce(total_tokens, prompt+completion)`；调用次数 `sum(coalesce(turn_count,1))` |
| 延迟统计 | 同上 `_LATENCY_EXPR`（L55-61） | 导入行无延迟，**必须排除**，否则 0ms 拉低均值/P95 |
| 管理权限 | `backend/app/services/permission_guard.py` | `/api/admin/accounts/...` 默认 GET→view、POST→create；需在 `ROUTE_OVERRIDES` 登记为 `accounts:update`；`tests/test_permissions.py` 会校验漏登记 |
| 路由挂载 | `backend/app/main.py` | 管理路由放进 `admin_guard`；公开接口直接 `app.include_router` |
| 中间件 | `gateway_rate_limit.py` 只限 `/v1/` `/mcp/` `/anthropic/`；`security_audit.py` 只审计 `/api/admin/` `/api/public/` `/api/voice/` | 新接口 `/api/usage/ingest` 不受影响（需自带限流/鉴权失败处理） |
| 日志列表/详情 | `routers/admin_logs.py`、`serializers.py log_to_out`、`schemas.py LogOut` | 需补新字段 |
| 前端 | React + react-query；`pages/Accounts.tsx`（详情页 L2009 有「此账号仅用于查询和展示额度」卡片）、`pages/Logs.tsx`、`lib/logView.ts`、`lib/api.ts` | 见第 4 节 |

---

## 1. 设计决策（已和用户确认）

1. **归属**：导入记录挂在对应的 Antigravity 上游账号下（`account_id`/`account_name`），Claude 模型也算（同样消耗 Google 订阅额度），`model` 保留真实名。
2. **缓存 Token 单独存并对齐口径**：新增 `cache_read_tokens` 列用于明细展示；与其他模型（OpenAI `prompt_tokens` 包含缓存命中）对齐，`prompt_tokens = input_tokens + cache_read_tokens`，`total_tokens = prompt_tokens + output_tokens`。
3. **账号映射用「采集令牌」**：在 Antigravity 账号详情页生成令牌，令牌本身绑定账号 → 采集端无需配置 `account_id`，多 Google 账号 / 多电脑天然支持。
4. **聚合粒度**：每行 = `(对话ID, 上海自然日, 模型)` 一个桶，`turn_count` = 调用次数（与网关「按会话聚合」的风格一致，避免 1 次调用 1 行刷屏）。
5. **幂等**：采集端每次上报桶的**绝对值**（从整份 transcript 重算），服务端按 `external_id` upsert；重复上报不重复计数，删除本地对话后服务端保留最后值。

---

## 2. 后端

### 2.1 模型（`backend/app/models.py`）
`RequestLog` 新增：
```python
# 外部导入去重键：agy:<对话ID>:<YYYY-MM-DD>:<model>；网关自身流量为 NULL
external_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
# 缓存命中的输入 Token（不计入 prompt/total）
cache_read_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
```
新表：
```python
class UsageIngestSource(Base):
    """本机用量采集端：一个令牌绑定一个上游账号。"""
    __tablename__ = "usage_ingest_sources"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("upstream_accounts.id", ondelete="CASCADE"), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)          # 如「家里电脑」
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)  # crypto.hash_api_key
    token_prefix: Mapped[str] = mapped_column(String(16), nullable=False)  # crypto.key_prefix
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_client_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_batch_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
```
令牌格式：`agy-` + `secrets.token_urlsafe(32)`，只在创建时明文返回一次。

### 2.2 迁移（`backend/app/db.py`）
新增 `_ensure_usage_ingest_columns(engine)`，在 `init_db()` 里放到 `_ensure_request_logs_have_no_parent_fks(engine)` **之后**：
```sql
ALTER TABLE request_logs ADD COLUMN external_id VARCHAR(200);      -- 若不存在
ALTER TABLE request_logs ADD COLUMN cache_read_tokens INTEGER;     -- 若不存在
CREATE UNIQUE INDEX IF NOT EXISTS ix_request_logs_external_id ON request_logs (external_id);
```
（SQLite 唯一索引允许多个 NULL，网关自身流量不受影响。）新表由 `create_all` 自动建。

删除账号：FK 已 `CASCADE`，但 SQLite 外键依赖 pragma，稳妥起见在 `services/account_refs.py detach_account_refs()` 里显式 `delete(UsageIngestSource).where(account_id==...)`。导入的日志行与网关日志一样保留（`account_name` 已冗余存储）。

### 2.3 统计口径（`backend/app/services/dashboard_stats.py`）
- `_LATENCY_EXPR` 外层加：`case((RequestLog.protocol == "antigravity", None), else_=<原表达式>)`，导入行不进延迟均值/P95/直方图。
- 新增函数供导入后调用：
```python
def recompute_days(db: Session, days: set[date]) -> None:
    """外部导入改动了历史日期时立即重算这些日聚合并刷新快照（今天由常规任务处理）。"""
    today = datetime.now(SHANGHAI_TZ).date()
    past = sorted(d for d in days if d < today)
    for day in past:
        with STATS_SCAN_LOCK:
            try:
                data = _compute_day_rollup(db, day)
            finally:
                db.rollback()
        _write_rollup(db, day, data)
    if past:
        for n in SNAPSHOT_DAYS:
            refresh_snapshot_from_rollups(db, n)
```
原因：导入行的 `updated_at` 取「桶内最后一次调用时间」（保证列表排序与日期分组正确），可能早于聚合水位，常规脏日检测会漏掉历史日期。
- `ROLLUP_SCHEMA` **不用**改（日聚合结构没变）。可选：在 `_compute_day_rollup` 增加 `cache_read_tokens` 汇总并在概览展示（需同时改 `RequestLogDailyStats`、schema、前端，并 `ROLLUP_SCHEMA = 3`），建议作为二期。

### 2.4 导入服务（新文件 `backend/app/services/usage_ingest.py`）
```python
PROTOCOL = "antigravity"
CLIENT_NAME = "Antigravity"
MAX_ROWS_PER_BATCH = 2000

def resolve_source(db, raw_token) -> UsageIngestSource | None   # hash 比对 + enabled + 账号存在且 provider == "antigravity"
def ingest(db, source, rows, *, client_ip, user_agent, client_version) -> dict
```
`ingest` 逻辑：
1. 校验每行（见 2.5 请求体）；`external_id` 必须以 `agy:` 开头，长度 ≤ 200；数值非负且有上限（单桶 ≤ 1e9）；时间可解析且不晚于 `now + 10min`。
2. 一次性 `select ... where external_id in (...)` 取已有行。
3. 不存在 → 新建 `RequestLog`：
   | 字段 | 值 |
   |---|---|
   | `account_id` / `account_name` / `account_source` | 令牌绑定账号的 id / name / `account.source` |
   | `api_key_id` / `api_key_name` | `None` / `f"采集 · {source.name}"` |
   | `protocol` | `"antigravity"` |
   | `model` / `requested_model` | 行里的 model |
   | `stream` / `status` / `http_status` | `False` / `"success"` / `200` |
   | `prompt_tokens` / `completion_tokens` / `total_tokens` | input / output / input+output |
   | `cache_read_tokens` | cache_read |
   | `turn_count` | calls |
   | `latency_ms` / `last_latency_ms` | `0` / `None` |
   | `session_key` | 对话 ID |
   | `client_name` / `user_agent` / `client_ip` | `"Antigravity"` / 采集端 UA / 请求来源 IP |
   | `created_at` / `updated_at` | 桶内首次 / 最后一次调用时间（naive UTC） |
   | `external_id` | 行里的 external_id |
4. 已存在 → 只有数值或时间变化时才更新上述 token/turn_count/updated_at 字段（不变则跳过，避免无谓脏日）。若已存在行属于其他账号，拒绝该行（计入 `rejected`），防止令牌串改他人数据。
5. 收集受影响日期（`created_at` 的上海日），提交后调用 `dashboard_stats.recompute_days`（失败只记日志不影响返回）。
6. 更新 `source.last_seen_at/last_ip/last_client_version/last_batch_rows`。
7. 返回 `{"inserted": n, "updated": n, "unchanged": n, "rejected": [{"external_id":..., "reason":...}]}`。

并发：同一 external_id 并发插入撞唯一索引时捕获 `IntegrityError`，回滚后按更新重试一次。

### 2.5 公开接收接口（新文件 `backend/app/routers/usage_ingest.py`，在 `main.py` 里 `app.include_router`）
```
POST /api/usage/ingest
Authorization: Bearer agy-xxxx
Content-Type: application/json
{
  "client": "antigravity-usage-collector", "version": "1.0.0",
  "rows": [
    {"external_id": "agy:393eae36-...:2026-12-15:gemini-4-neon-high",
     "session_id": "393eae36-...", "model": "gemini-4-neon-high",
     "calls": 120, "input_tokens": 812345, "output_tokens": 98765, "cache_read_tokens": 23456789,
     "first_at": "2026-12-15T15:35:04Z", "last_at": "2026-12-15T18:02:11Z"}
  ]
}
```
- 401：令牌缺失/无效/停用；403：绑定账号不是 Antigravity 或已删除；413：行数 > 2000；422：请求体非法（沿用全局统一错误体）。
- 鉴权失败限流：复用 `login_gate.LoginGate` 的思路，按 IP 10 次/15 分钟失败锁定（新建实例，别和登录共用计数）。
- 另加 `GET /api/usage/ingest/ping`（同鉴权）返回 `{"ok": true, "account_name": ..., "source_name": ...}`，供安装脚本自检。
- 请求体上限：在路由里读 `content-length` > 5 MB 直接 413。

### 2.6 管理接口（加到 `routers/admin_accounts.py`，或新建 `routers/admin_usage_ingest.py` 并加入 `admin_guard`）
```
GET    /api/admin/accounts/{account_id}/usage-sources            -> 列表（不含明文）        权限 accounts:view
POST   /api/admin/accounts/{account_id}/usage-sources            -> {name}，返回含一次性明文 token   权限 accounts:update
PATCH  /api/admin/accounts/{account_id}/usage-sources/{source_id} -> {name?, enabled?}       权限 accounts:update
DELETE /api/admin/accounts/{account_id}/usage-sources/{source_id}                           权限 accounts:update
GET    /api/admin/accounts/{account_id}/usage-summary?days=30    -> 该账号导入用量汇总（调用/输入/输出/缓存，按日、按模型）权限 accounts:view
```
- 仅 `provider == "antigravity"` 的账号允许创建（否则 400）。
- `permission_guard.ROUTE_OVERRIDES` 登记：POST / PATCH / DELETE 三条 → `"accounts:update"`。
- `schemas.py` 新增 `UsageSourceOut`、`UsageSourceCreate`、`UsageSourceCreated(token: str)`、`UsageSourceUpdate`、`UsageSummaryOut`。
- `usage-summary` 直接对 `request_logs` 按 `account_id + protocol='antigravity' + created_at 范围` 聚合（数据量小，无需走日聚合）。

### 2.7 日志接口补字段
- `models.RequestLog` → `schemas.LogOut` 加 `cache_read_tokens: int | None = None`、`external: bool = False`（`external_id is not None`）。
- `serializers.log_to_out` 填充；`admin_logs._LIST_COLUMNS` 加 `RequestLog.cache_read_tokens`、`RequestLog.external_id`。
- 详情接口对导入行：内容库里没有消息，`message_count=0` 已能正常返回，无需改。

---

## 3. 本地采集端

### 3.1 采集脚本（新文件 `scripts/antigravity_usage_collector.py`，**只用标准库**，Python 3.9+）
命令行：
```
python antigravity_usage_collector.py --server https://你的站点 --token agy-xxx [--brain-dir PATH] [--state PATH] [--dry-run] [--full] [--once]
```
也支持环境变量 `AGY_USAGE_SERVER` / `AGY_USAGE_TOKEN`，或配置文件 `%APPDATA%\agy-usage\config.json`。

逻辑：
1. `brain_dir` 默认 `Path.home()/".gemini"/"antigravity"/"brain"`。
2. 状态文件（默认 `%APPDATA%\agy-usage\state.json`）：`{ "<对话ID>": {"size": int, "mtime": float, "sent": {"<external_id>": [calls,in,out,cache,last_at]}} }`。
3. 遍历 `brain/*/.system_generated/logs/transcript.jsonl`，`size/mtime` 未变则跳过（`--full` 强制全部）。
4. 变化的文件整份流式读取（逐行 `json.loads`，坏行跳过；文件可能正被写入，最后一行不完整时忽略）：
   - 只取含 `input_tokens` 的行；`model = obj.get("model") or ("antigravity-checkpoint" if obj.get("type")=="CHECKPOINT" else "unknown")`
   - `day` = `created_at` 转 `Asia/Shanghai`（固定 +8，不依赖 tzdata）的日期
   - 桶 `(conv_id, day, model)` 累加 calls/in/out/cache，记录 first_at/last_at
5. 与状态里的 `sent` 比较，只上报有变化的桶；按 500 行一批 POST，指数退避重试 3 次；全部成功后才写回状态（原子写：先写 `.tmp` 再 `os.replace`）。
6. `--dry-run` 只打印汇总表不发送；输出简要日志到 `%APPDATA%\agy-usage\collector.log`（滚动 1 MB）。
7. 单实例锁：`state.json.lock`（`os.open(..., O_CREAT|O_EXCL)`，超过 10 分钟视为陈旧锁删除）。

### 3.2 Windows 安装脚本（新文件 `scripts/install-antigravity-collector.ps1`）
- 参数：`-Server`、`-Token`、`-IntervalMinutes 10`、`-Uninstall`。
- 步骤：检测 `python`/`py`；把采集脚本复制到 `%APPDATA%\agy-usage\`；写 `config.json`；调用 `GET /api/usage/ingest/ping` 自检；先跑一次 `--full` 做历史回填；用 `Register-ScheduledTask` 创建「AgyUsageCollector」任务（登录时触发 + 每 N 分钟重复，`pythonw.exe` 无窗口运行，当前用户、不需要管理员）。
- `-Uninstall` 删除计划任务与目录。
- 注意文件编码：PowerShell 5.1 读无 BOM 的 UTF-8 脚本时中文会乱码 → `.ps1` 保存为 **UTF-8 with BOM**，或脚本内只用英文输出。

### 3.3 可选：Antigravity Hook 实时触发
Antigravity 支持 `hooks.json` 生命周期事件（详见内置技能 `agy-customizations`）。可在「每轮结束」事件里执行 `pythonw %APPDATA%\agy-usage\antigravity_usage_collector.py --once`，实现近实时；hook 只负责触发，数据仍从 transcript 读。实施前先读技能文档确认事件名与配置位置；计划任务仍保留作兜底。

### 3.4 前端提供下载
把采集脚本和安装脚本作为静态下载暴露（例如放进 `backend/app` 的下载路由或前端 `public/`），让账号详情页的「一键安装命令」可以直接引用：
```powershell
iwr https://你的站点/downloads/install-antigravity-collector.ps1 -OutFile $env:TEMP\agy.ps1; powershell -ExecutionPolicy Bypass -File $env:TEMP\agy.ps1 -Server https://你的站点 -Token agy-xxxx
```

---

## 4. 前端

### 4.1 `lib/api.ts`
- `LogItem` 加 `cache_read_tokens?: number | null`、`external?: boolean`。
- 新类型 `UsageSource`、`UsageSourceCreated`、`UsageSummary`；新方法 `usageSources(accountId)`、`createUsageSource(accountId, name)`、`updateUsageSource(...)`、`deleteUsageSource(...)`、`usageSummary(accountId, days)`。

### 4.2 新组件 `components/UsageIngestCard.tsx`，用于 `pages/Accounts.tsx` 详情页
在 `account.quota_only` 分支（L2009）中，当 `account.provider === 'antigravity'` 时，把「此账号仅用于查询和展示额度」替换为：
- **用量汇总**：近 7/30 天调用次数、输入/输出/缓存 Token、按模型 Top 列表；按钮「查看请求记录」→ `/logs?account_id=<id>&protocol=antigravity`。
- **采集端列表**：名称、令牌前缀、启用开关、最后上报时间（超过 1 小时标黄，「从未上报」标灰）、最后 IP/版本、删除。
- **新建采集端**对话框：输入名称 → 显示一次性令牌 + 可复制的一键安装命令 + 手动运行命令，并提示「关闭后无法再次查看令牌」。
- 权限：查看需要 `accounts:view`，增删改用 `<Can code="accounts:update">` 包裹。

### 4.3 `pages/Logs.tsx` 与 `lib/logView.ts`
- `PROTOCOL_LABELS.antigravity = 'Antigravity'`；`PROTOCOL_ENTRY.antigravity = '本机采集导入'`。
- 协议筛选下拉加 `<option value="antigravity">Antigravity</option>`。
- 从 URL 读取 `account_id` / `protocol` 作为初始筛选（配合 4.2 的跳转）。
- `SessionRow`：`item.external` 时显示「导入」Badge；延迟位置显示「—」而不是 `0ms`；`api_key_name` 已是「采集 · xxx」可直接显示；有 `cache_read_tokens` 时 tooltip 显示「缓存命中 X Token（不计入总量）」。
- `buildExecutionSteps`（`logView.ts` L192）：`log.protocol === 'antigravity'` 时改为三步：「Antigravity 客户端调用」→「本机采集端上报（api_key_name）」→「归属上游账号」，不显示网关鉴权/上游调用延迟。
- `pages/LogDetail.tsx`：导入行没有消息内容，显示说明「此记录由本机采集端从 Antigravity 会话日志汇总导入，仅含用量，不含对话内容」。

### 4.4 概览（可选二期）
`dashboard-summary.tsx` 中按来源拆分「网关 / Antigravity」的对比；需要后端日聚合加按 protocol 维度，属于二期。

---

## 5. 测试（`backend/tests/`）
新建 `test_usage_ingest.py`，参照现有 `test_antigravity.py` / `test_accounts.py` 的夹具：
1. 创建 Antigravity 账号 → 管理接口创建采集端，返回明文令牌，库里只存 hash。
2. 非 antigravity 账号创建采集端 → 400。
3. `/api/usage/ingest`：无令牌 401、错令牌 401、停用 401、账号被删 403。
4. 首次上报插入；同数据重复上报 `unchanged`；数值变化 `updated`；行数 >2000 → 413。
5. 写入字段正确：`protocol`、`account_id`、`total_tokens = in+out`（不含缓存）、`cache_read_tokens`、`turn_count`、时间。
6. 已存在行属于其他账号时拒绝。
7. 统计：导入历史日期后 `request_log_daily_stats` 对应日已更新；`_LATENCY_EXPR` 不计导入行（avg/p95 不变）。
8. `tests/test_permissions.py` 通过（新管理路由都能解析出权限码）。
9. 采集脚本单测（`tests/test_collector.py`，直接 import 脚本模块）：用临时目录造 transcript（含坏行、CHECKPOINT 无 model、跨上海日的时间），验证分桶、增量（状态文件）与 `--dry-run`。

运行：`cd backend; ..\.venv\Scripts\python -m pytest tests/test_usage_ingest.py tests/test_permissions.py -q`；前端 `cd frontend; npm run build`（含 `tsc -b`）与 `npm run lint`。

---

## 6. 文档
- `README.md` 功能列表加一条「Antigravity 用量采集」，并新增小节：原理、在账号详情页生成令牌、一键安装、手动运行、卸载、隐私说明（**只上报模型名、Token 数、时间、对话 ID，不上传任何对话内容**）。
- `.monkeycode/specs/2026-12-17-antigravity-usage-ingest/` 下按现有惯例补 `requirements.md` / `design.md` / `tasklist.md`（可由本文拆分）。

---

## 7. 实施顺序与验收
| 步骤 | 内容 | 验收 |
|---|---|---|
| 1 | 2.1 模型 + 2.2 迁移 | 启动后 `PRAGMA table_info(request_logs)` 有两列、唯一索引存在、新表存在 |
| 2 | 2.4 服务 + 2.5 公开接口 + 2.3 统计口径 | curl 上报样例返回 inserted；概览 Token/调用数增加、延迟不变 |
| 3 | 2.6 管理接口 + 权限登记 + 2.7 日志字段 | 权限测试通过 |
| 4 | 3.1 采集脚本 | `--dry-run` 输出与第 0.1 节统计一致（≈880 次调用） |
| 5 | 3.2 安装脚本（+3.3 可选 hook、3.4 下载） | 计划任务存在，10 分钟内新对话出现在请求记录 |
| 6 | 第 4 节前端 | `npm run build` 通过；账号详情页可建令牌、看汇总；日志页可筛选 Antigravity |
| 7 | 第 5 节测试 + 第 6 节文档 | 全部测试通过 |

## 8. 风险与注意
- **transcript 格式可能随 Antigravity 升级变化**：采集端容错 + 服务端校验；格式变了时采集端打印警告而不是上报错误数据。
- **缓存 Token 体量巨大**（约为普通输入的 30 倍），默认不计入总量；如需「按计费口径」统计，可后续在概览加开关。
- **CHECKPOINT 步骤无模型名**，统一记为 `antigravity-checkpoint`，便于单独查看。
- **删除本地对话会丢源数据**：服务端保留已导入值；建议计划任务间隔 ≤ 10 分钟。
- **不要**把 Antigravity 订阅流量反代进网关（违反服务条款、有封号风险）；本方案只读本地日志。
