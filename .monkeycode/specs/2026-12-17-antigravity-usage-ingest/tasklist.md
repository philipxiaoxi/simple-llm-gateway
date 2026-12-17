# Antigravity 用量采集任务清单

Feature Name: 2026-12-17-antigravity-usage-ingest
Updated: 2026-12-17

## Backend

- [x] `models.py`：`RequestLog` 增加 `external_id`、`cache_read_tokens` 与唯一索引；新增 `UsageIngestSource`。
- [x] `db.py`：新增 `_ensure_usage_ingest_columns`，在 `_ensure_request_logs_have_no_parent_fks` 之后执行。
- [x] `services/account_refs.py`：删除账号时显式清理 `UsageIngestSource`，保留已导入请求日志。
- [x] `services/dashboard_stats.py`：Antigravity 导入行排除延迟统计；新增 `recompute_days`。
- [x] `services/usage_ingest.py`：令牌校验、行校验、幂等 upsert、冲突重试、来源最后上报信息更新、历史日重算。
- [x] `routers/usage_ingest.py`：`POST /api/usage/ingest`、`GET /api/usage/ingest/ping`、请求体大小与行数限制、鉴权失败独立限流、脚本下载路由。
- [x] `routers/admin_usage_ingest.py`：采集端列表/创建/更新/删除与账号用量汇总接口。
- [x] `services/permission_guard.py`：登记采集端写接口为 `accounts:update`，并补全 OIDC 相关放行路径。
- [x] `schemas.py` / `serializers.py` / `routers/admin_logs.py`：日志输出 `cache_read_tokens` 与 `external`，列表列包含新字段。
- [x] `main.py`：挂载公开路由、下载路由与管理路由，加入 `admin_guard`。
- [x] `Dockerfile`：复制采集脚本与安装脚本到镜像 `/app/scripts/`。

## 采集端与安装

- [x] `scripts/antigravity_usage_collector.py`：仅标准库采集脚本；CLI/环境变量/配置文件；分桶、状态增量、分批重试、原子写状态、单实例锁、日志滚动、`--dry-run` / `--full` / `--once`。
- [x] `scripts/install-antigravity-collector.ps1`：UTF-8 BOM；检测 Python 3.9+、安装文件、ping 自检、历史回填、注册当前用户计划任务、`-Uninstall`。

## Frontend

- [x] `lib/api.ts`：新增用量类型与 API 方法，扩展 `LogItem`。
- [x] `components/UsageIngestCard.tsx`：账号详情页用量汇总、采集端管理、一次性令牌弹窗与安装/运行命令。
- [x] `pages/Accounts.tsx`：Antigravity `quota_only` 账号渲染 `UsageIngestCard`。
- [x] `lib/logView.ts`：新增 Antigravity 协议标签/入口与三步执行链路。
- [x] `pages/Logs.tsx`：Antigravity 筛选、URL 初始筛选、导入 Badge、缓存 tooltip、导入行延迟 `—`。
- [x] `pages/LogDetail.tsx`：导入行显示仅含用量的说明与缓存/延迟展示。

## 测试与文档

- [x] `backend/tests/test_usage_ingest.py`：管理接口、鉴权、幂等、字段、413、跨账号拒绝、统计口径、权限。
- [x] `backend/tests/test_collector.py`：分桶容错、dry-run、增量状态、`--full`、重试退避。
- [x] 更新 `backend/tests/conftest.py` 重置采集端鉴权限流。
- [x] `README.md`：功能列表与「Antigravity 用量采集」小节（原理、令牌、一键安装、手动运行、卸载、隐私）。
- [x] `.monkeycode/specs/2026-12-17-antigravity-usage-ingest/`：需求、设计、任务清单。

## 验证

- [x] `pytest tests/test_usage_ingest.py tests/test_collector.py tests/test_permissions.py tests/test_dashboard_stats.py`
- [x] `frontend: npm run build`（使用 Node 22 环境）
- [x] 修改文件定向 eslint 通过（全量 lint 仍存在既有 `assistant/` 文件报错）
- [x] 本机 `--dry-run` 核对：893 次调用、输入 4,940,972、输出 1,211,376、缓存读取 142,467,365
