# Antigravity（Google AI Pro）上线运维手册

面向：运维 / 值班同学
对应版本：提交 `dd85780` 及之后
适用场景：把个人 Google AI Pro / Ultra 订阅额度接入本网关，对外提供 OpenAI / Anthropic 协议

> ⚠️ **先看风险，再动手**
> 这是**非官方通道**：网关模拟 Antigravity 客户端调用 Google 内部接口，违反 Google 消费者条款。
> 可能的结果是**该 Google 账号被封**（连同 Gmail / Drive / 相册一起），也可能是接口变更后直接不可用。
> 因此：只接自用或小范围账号，**不要对外售卖、不要写进 SLA、不要当唯一上游**。
> 详见 `docs/antigravity-oauth.md`。

---

## 1. 上线前检查清单

| 检查项 | 命令 / 位置 | 通过标准 |
| --- | --- | --- |
| 代码版本 | `git -C ~/projects/simple-llm-gateway log --oneline -1` | 包含 `feat(providers): 新增 Antigravity` |
| 出网能力 | `curl -sS -o /dev/null -w '%{http_code}\n' -m 8 https://daily-cloudcode-pa.googleapis.com/` 与 `https://cloudcode-pa.googleapis.com/` | 两个都非 `000`（有响应即可，401/404 都算通） |
| OAuth 客户端凭据 | `.env` 里有 `GEMINI_OAUTH_CLIENT_ID`、`GEMINI_OAUTH_CLIENT_SECRET` | 两项非空 |
| 前端是否已更新 | 浏览器打开账号页，授权弹窗应显示 `localhost:8086` 提示 | 旧文案说明前端没重新构建 |
| 依赖是否变化 | 本功能未新增 Python 依赖 | 不需要重新 `pip install` |

凭据取值位置：`~/projects/AIClient2API/src/auth/gemini-oauth.js` 的 `gemini-antigravity` 配置项。
**这两个值不进仓库**，只放 `.env`，权限 `600`。

```bash
cd ~/projects/simple-llm-gateway
chmod 600 .env
grep -q '^GEMINI_OAUTH_CLIENT_ID=.\+' .env && echo "client id ok"
grep -q '^GEMINI_OAUTH_CLIENT_SECRET=.\+' .env && echo "client secret ok"
```

> 不要 `cat .env`、不要把值贴到工单或聊天里。

---

## 2. 发布

### 2.1 拉代码

```bash
cd ~/projects/simple-llm-gateway
git pull --ff-only
git log --oneline -1
```

### 2.2 重启后端（进程方式，当前服务器）

```bash
# 只重启后端，前端/代理不动
pkill -f "uvicorn app.main:app" || true
scripts/dev-stack.sh start
curl -fsS http://127.0.0.1:8000/health
```

日志位置：`/tmp/opencode/gateway-backend.log`
看不到日志就 `tail -n 100 /tmp/opencode/gateway-backend.log`。

### 2.3 重启（Docker 方式）

```bash
cd ~/projects/simple-llm-gateway
docker compose build gateway     # 前端会一起构建进镜像
docker compose up -d gateway
docker compose logs -f --tail=100 gateway
```

### 2.4 前端构建（重要）

本功能改了 `frontend/src/pages/Accounts.tsx` 和 `src/lib/api.ts`：

- 用 Docker 部署 → 2.3 的 `build` 已包含前端，无需额外操作。
- 用 `FRONTEND_DIST=frontend/dist` 部署 → **必须重新构建前端**，否则授权弹窗还是旧文案、回调接口还是旧路径。
- 没有 `frontend/dist`、直接跑 Vite dev（5173）→ 重启 Vite 即可。

构建命令（在有内存的机器/CI 上跑，**不要在这台服务器跑**）：

```bash
cd frontend && npm ci && npm run build
```

### 2.5 发布后自检（1 分钟）

```bash
curl -fsS http://127.0.0.1:8000/health
grep -i "antigravity" /tmp/opencode/gateway-backend.log | tail -20   # 启动期无异常即可
```

---

## 3. 创建上游账号并授权

### 3.1 后台创建账号

后台 → 上游账号 → 新建：

- 名称：`Gemini-Pro`（自定义，建议带账号归属，如 `gemini-pro-main`）
- 供应商：**Antigravity（Google AI Pro）**
- Base URL：保持默认 `https://daily-cloudcode-pa.googleapis.com`
  （成功优先；失败时会自动降级到 `cloudcode-pa`，与官方客户端 daily → prod 顺序一致，不要手改）

保存后记下账号 ID（例如 `#7`）。

### 3.2 走授权

1. 账号行 → 操作菜单 → **去授权**
2. 浏览器会打开 Google 登录页。**必须用订阅 AI Pro 的那个 Google 账号登录**（App Store 内购也可以，订阅跟账号走）
3. 同意后浏览器会跳到 `http://localhost:8086/?state=...&code=...`
   - 页面打不开 → **正常**，因为回调指向操作者本机
   - 复制**地址栏整条链接**
4. 粘回后台弹窗 → 完成授权

粘贴的必须是完整链接（含 `code`），只粘 code 也支持；粘授权页网址本身会被拒绝。

> 如果是无头服务器操作：把「去授权」生成的链接复制到任意一台有浏览器的电脑上打开，
> 完成后再把回调链接粘回后台即可。网关本身不需要能访问浏览器。

### 3.3 授权后必须做的三步

| 步骤 | 位置 | 预期结果 |
| --- | --- | --- |
| ① 探测 | 账号菜单 → 探测 | `ok project=projects/... tier=...` |
| ② 拉取模型 | 账号菜单 → 拉取模型 | 出现 `gemini-*` / `claude-*` 列表 |
| ③ 查额度 | 账号菜单 → 查询额度 | 显示 `5h` / `weekly` 窗口和剩余百分比 |

如果探测返回 `project=-` 且耗时 5–60 秒，是网关在自动执行 `onboardUser` 开通项目，属正常；
超时会提示「onboardUser 超时」，稍后重试探测即可。

---

## 4. 命令行验证（正式流量前必做）

```bash
cd ~/projects/simple-llm-gateway
.venv/bin/python scripts/antigravity_check.py            # 自动取第一个 antigravity 账号
.venv/bin/python scripts/antigravity_check.py 7          # 指定账号 ID
.venv/bin/python scripts/antigravity_check.py 7 --chat "你好" --stream
```

期望输出四段：

```
[1/4] token 刷新成功
[2/4] loadCodeAssist 成功 project=projects/xxx tier=...
[3/4] 可用模型 N 个
[4/4] 额度窗口：5 小时额度 ... 周额度 ...
```

失败时脚本会打印上游原始报文，直接对照第 7 节排错表。

---

## 5. 对外提供服务的绑定步骤

1. Keys 页面新建 Key（或在已有 Key 上「编辑 → 绑定账号」）
2. 绑定刚建的 Antigravity 账号
3. 客户端配置：
   - OpenAI 协议：`{APP_BASE_URL}/v1`，模型名用拉取到的模型 ID
   - Anthropic 协议：`{APP_BASE_URL}`，Key 同一把
4. 冒烟：

```bash
KEY="<网关 Key>"
curl -sS "$APP_BASE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"<模型ID>","messages":[{"role":"user","content":"ping"}],"max_tokens":32}'
```

**多账号兜底**：同一个 Key 绑定多个上游账号，按绑定顺序失败转移。Antigravity 额度是 5 小时 + 周窗口，
额度用尽会返回 429，此时只能等重置或切到别的上游。

---

## 6. 日常监控

| 看什么 | 位置 | 关注点 |
| --- | --- | --- |
| 请求日志 | 后台 → 请求日志 | 该账号的 4xx/5xx 比例、`TOS_VIOLATION`、`RESOURCE_EXHAUSTED` |
| 上游账号卡片 | 后台 → 上游账号 | 探测状态、额度更新时间、模型更新时间 |
| 定时任务 | 后台 → 定时任务 | 「OAuth Token 刷新」是否正常（已包含 Google 账号） |
| 网关进程 | `curl /health` | 探活失败先看后端日志 |

建议告警关键字（日志）：

- `TOS_VIOLATION` → **立即停用账号**，不要重试
- `invalid_client` → OAuth 客户端凭据失效，需换 `GEMINI_OAUTH_CLIENT_ID/SECRET`
- `Google 授权失效` / `401` → 重新授权
- `onboardUser 超时` → 项目开通失败，重试探测

---

## 7. 故障处置

| 现象 | 原因 | 处置 |
| --- | --- | --- |
| 点「去授权」返回 400「未配置 GEMINI_OAUTH_CLIENT_ID」 | `.env` 缺凭据 | 补两个变量后重启后端 |
| 授权页 `invalid_client` | Google 下线了该客户端 | 换凭据（见第 8 节），重启 |
| 授权后探测 401 / 提示重新授权 | refresh token 失效 | 重新走授权 |
| 探测 `project=-` 且很快返回 | 账号无开通资格（地区/年龄/Workspace） | 看上游返回的 `ineligibleTiers` 原因码，换账号 |
| 请求 429「额度已用尽」 | 5h / 周额度耗尽 | 等重置时间；不要循环重试 |
| 请求 429 但没有 `details` / `Retry-After`，换 low 也一样 | 系统提示词命中 Antigravity 假 429 指纹（如 `tools.opencode.session_move`、`<system-conventions>`） | 协议层已做等价替换；仍出现时抓 `systemInstruction` 做二分 |
| 403 + `TOS_VIOLATION` | Google 判定违规 | **立刻停用账号**，评估封号影响，不要换 IP 重试 |
| 模型列表为空 | 未开通项目 / 无 entitlement | 先探测成功再拉取；看脚本打印的原始响应 |
| 非流式请求返回空 | 该模型只支持流式 | 网关已自动改流式合并；仍为空跑自检脚本复现 |
| 工具调用报 `tool_use.id` / signature | 上游协议变化 | 对照 `docs/antigravity-oauth.md` 的协议要点，更新协议层 |
| 旧前端打不开授权 | 前端没重新构建 | 见 2.4 |

常用命令：

```bash
# 看最近错误
grep -iE "antigravity|cloudcode|oauth" /tmp/opencode/gateway-backend.log | tail -50

# 失败请求的具体上游报文：后台「记录审计」→ 打开失败记录 → 「上游错误详情」
# （包含实际命中的端点、上游 HTTP / google.rpc 状态码、请求 ID、额度恢复时间、端点重试记录）

# 单账号重新探测（后台点按钮等价）
# 或直接跑自检脚本
.venv/bin/python scripts/antigravity_check.py <账号ID>
```

---

## 8. 维护

### 8.1 客户端凭据轮换

Google 换客户端时会报 `invalid_client`：

1. 从参考实现或 Google Cloud Console 取新的 client id / secret
2. 更新 `.env` 的 `GEMINI_OAUTH_CLIENT_ID` / `GEMINI_OAUTH_CLIENT_SECRET`
3. 重启后端
4. **所有账号都需要重新授权**（旧 refresh token 绑定在旧客户端上）

### 8.2 UA 版本号

`ANTIGRAVITY_USER_AGENT` 默认值形如：

```
antigravity/cli/1.5.18 (aidev_client; os_type=linux; arch=amd64; cl=1030252320; auth_method=consumer)
```

如果上游开始判定「非官方客户端」，先更新版本号/`cl` 段（参考实现会跟进），改 `.env` 后重启。

### 8.3 协议变更

上游改字段时，优先看这三个文件（按修改成本排序）：

1. `backend/app/providers/antigravity_protocol.py`（字段、工具、流式）
2. `backend/app/providers/antigravity.py`（端点、错误、非流式改流式）
3. `backend/app/services/gemini_oauth.py`（OAuth、项目、模型、额度）

改完必须跑自检脚本 + `backend/tests/test_antigravity.py`（本机只跑受影响文件，不要跑全量）。

---

## 9. 停用与回滚

按影响面从小到大：

| 级别 | 操作 | 影响 |
| --- | --- | --- |
| 1. 停用账号 | 后台账号 → 状态改为「停用」 | 该账号不再被调度，其他上游不受影响 |
| 2. 解绑 Key | Key 编辑 → 移除该账号 | 对外流量不再走它 |
| 3. 回滚代码 | `git revert dd85780`（或 `git checkout 7b41d62`）并重启 | 移除供应商入口 |

**无数据库变更**，回滚代码不需要迁移；账号表里残留的 `provider=antigravity` 记录不会再被路由，
如要彻底清理可在后台删除该账号。

回滚后前端也需要重新构建，否则账号页仍显示 Antigravity 选项。

---

## 10. 能力边界（对外沟通口径）

- 额度是 Antigravity 的 **5 小时 + 周窗口**，不是无限量；用完只能等或买 AI 点数。
- 并发/速率受上游限制，网关不做额外扩容。
- 流式正常；非流式对 `claude-*`、`gemini-3-pro*`、`*image*` 内部仍走流式合并，首字延迟略高。
- 请求日志会记录 thinking 内容，按现有正文留存策略处理，不要额外导出。
- **不要承诺 SLA**：上游随时可能变更或封号。
- 该通道**只接自用账号**；对外转售违反 Google 条款，也可能牵连公司主体。

---

## 11. 值班速查卡

```
配置：.env 里 GEMINI_OAUTH_CLIENT_ID / GEMINI_OAUTH_CLIENT_SECRET（600 权限，不进仓库）
重启：pkill -f "uvicorn app.main:app"; scripts/dev-stack.sh start; curl /health
授权：后台账号 → 去授权 → 用订阅账号登录 → 粘 localhost:8086 回调链接
验证：.venv/bin/python scripts/antigravity_check.py <账号ID> --chat "你好" --stream
额度：后台账号 → 查询额度（5h / weekly）
红线：出现 TOS_VIOLATION 立刻停用账号并上报；不要把凭据贴到工单
回滚：后台停用账号 → Key 解绑 → git revert dd85780 + 重启 + 重建前端
文档：docs/antigravity-oauth.md（协议细节）、docs/antigravity-ops-runbook.md（本文件）
```
