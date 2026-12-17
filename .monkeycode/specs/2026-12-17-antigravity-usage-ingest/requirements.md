# Antigravity 用量采集需求文档

Feature Name: 2026-12-17-antigravity-usage-ingest
Updated: 2026-12-17

## Introduction

Antigravity（Google AI Pro / Ultra）账号在本站仅用于查询和展示额度，客户端消耗不经过网关。为了统计总体 AI 使用情况，提供本机采集端读取 Antigravity 本地会话日志，将调用次数与 Token 幂等上报到网关，归入对应 Antigravity 账号并合并进请求日志与概览统计。

## Glossary

- **采集端**：运行在用户电脑上的脚本（`scripts/antigravity_usage_collector.py`），只读本地 `transcript.jsonl`。
- **采集令牌**：`agy-` 前缀的一次性明文令牌，绑定一个 Antigravity 上游账号，服务端只保存哈希。
- **用量桶**：`(对话ID, 上海自然日, 模型)` 维度聚合的一条导入记录，`external_id` 形如 `agy:<对话ID>:<YYYY-MM-DD>:<model>`。
- **缓存 Token**：`cache_read_tokens`，单独存储，不计入 `prompt_tokens` / `total_tokens`。

## Requirements

### Requirement 1 用量归属与字段

**User Story:** AS 管理员, I want 把 Antigravity 客户端用量记到对应账号下, so that 可以和其他网关流量一起统计。

#### Acceptance Criteria

1. 导入记录使用 `protocol="antigravity"`，`account_id` / `account_name` / `account_source` 取令牌绑定账号。
2. 与其他模型的口径对齐：`prompt_tokens = input_tokens + cache_read_tokens`，`completion_tokens = output_tokens`，`total_tokens = prompt_tokens + completion_tokens`（缓存命中计入输入/总量）。
3. `cache_read_tokens` 独立列保存用于明细展示（是输入 Token 的子集）；`turn_count` 为桶内调用次数。
4. `created_at` / `updated_at` 为桶内首次 / 最后一次调用时间（UTC naive）。

### Requirement 2 幂等上报

**User Story:** AS 管理员, I want 重复上报不重复计数, so that 采集端可以安全重试。

#### Acceptance Criteria

1. 同一 `external_id` 重复上报相同数值返回 `unchanged`。
2. 数值或时间变化时更新对应字段并返回 `updated`。
3. 已存在记录属于其他账号时拒绝该行。
4. 单批最多 2000 行，超出返回 413；请求体超过 5 MB 返回 413；非法请求体返回 422。
5. 同一 `external_id` 并发插入撞唯一索引时回滚并按更新重试一次。

### Requirement 3 鉴权与限流

**User Story:** AS 管理员, I want 采集令牌安全可控, so that 泄露后可以停用。

#### Acceptance Criteria

1. `POST /api/usage/ingest` 与 `GET /api/usage/ingest/ping` 使用 `Authorization: Bearer agy-...`。
2. 令牌缺失/无效/停用返回 401；绑定账号已删除或不是 Antigravity 返回 403。
3. 鉴权失败按 IP 10 次 / 15 分钟窗口锁定，独立于登录限流，锁定返回 429。
4. 管理接口可列出、创建、改名/启停、删除采集端；非 Antigravity 账号创建返回 400；明文令牌只在创建响应返回一次。
5. 所有新增管理接口登记权限映射（GET `accounts:view`，写操作 `accounts:update`）；删除账号时清理采集端，已导入日志保留。

### Requirement 4 统计口径

**User Story:** AS 管理员, I want 导入用量进入统计但不污染延迟, so that 概览数据准确。

#### Acceptance Criteria

1. 导入行计入请求次数与 Token 日聚合；导入历史日期后立即重算对应日聚合与快照。
2. 导入行不进入延迟均值、P95 与延迟直方图。
3. 日志列表/详情返回 `cache_read_tokens` 与 `external` 标记。

### Requirement 5 本地采集端与界面

**User Story:** AS 管理员, I want 方便地安装、查看和卸载采集端, so that 不需要手工维护数据。

#### Acceptance Criteria

1. 采集脚本仅使用 Python 标准库，支持 `--server` / `--token` / `--brain-dir` / `--state` / `--dry-run` / `--full` / `--once`、环境变量与 `config.json`。
2. 解析容错：坏行、缺字段跳过；`CHECKPOINT` 无 `model` 记为 `antigravity-checkpoint`；按上海自然日（固定 UTC+8）分桶。
3. 状态文件记录文件 size/mtime 与已上报桶快照，只上报变化桶；按 500 行分批，指数退避重试 3 次；全部成功后原子写状态；单实例锁超过 10 分钟视为陈旧。
4. Windows 安装脚本提供一键安装与卸载，注册当前用户计划任务，无需管理员。
5. 账号详情页 Antigravity 账号展示用量汇总、采集端列表、新建令牌弹窗与一键安装命令；日志页支持 Antigravity 协议筛选、导入标记、缓存 tooltip 与三步执行链路；日志详情提示仅含用量。
6. 隐私：只上报模型名、Token 数、时间与对话 ID，不上传对话内容。
