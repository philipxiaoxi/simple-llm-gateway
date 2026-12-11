# Antigravity（Google AI Pro / Ultra）逆向接入

把个人 Google AI Pro / Ultra 订阅额度接进网关，对外仍然只暴露 OpenAI / Anthropic 两种协议。

> **定位：自用试验功能，不是官方 API 通道。**
> 上游是 Google 内部的 `daily-cloudcode-pa.googleapis.com` / `cloudcode-pa.googleapis.com`，
> 协议靠模拟 Antigravity 客户端实现；
> 违反 Google 消费者条款，可能封号（封的是 Google 账号本身），也可能随时改协议导致不可用。
>
> 实现参照了开源项目 [AIClient2API](https://github.com/justlovemaki/AIClient2API) 的实测结论
> （`decode/antigravity/接口手册.md` 与 `src/providers/gemini/antigravity-core.js`），
> 关键字段都是那边抓包/反解出来的，不是猜的。
>
> 出问题先动这三个文件：
>
> - `backend/app/services/gemini_oauth.py`：OAuth、token 刷新、项目开通、模型/额度查询
> - `backend/app/providers/antigravity.py`：请求发起、端点降级、探测与模型列表
> - `backend/app/providers/antigravity_protocol.py`：OpenAI ↔ Gemini 消息、工具、流式转换

## 前提

0. 配好 `GEMINI_OAUTH_CLIENT_ID` / `GEMINI_OAUTH_CLIENT_SECRET`：
   这是 Antigravity 桌面客户端的 OAuth 凭据，仓库里**不分发**。
   可从参考实现 [AIClient2API](https://github.com/justlovemaki/AIClient2API) 的
   `src/auth/gemini-oauth.js`（`gemini-antigravity` 配置项）获取，或按同样参数在
   Google Cloud Console 建一个桌面（Desktop）OAuth 客户端。
1. 网关上能直连 `accounts.google.com`、`oauth2.googleapis.com`、`daily-cloudcode-pa.googleapis.com`
   与 `cloudcode-pa.googleapis.com`（两个 cloudcode 端点都要通，不要依赖浏览器代理）。
2. 订阅账号是你自己的 Google 账号（App Store 内购也可以，订阅跟着 Google 账号走）。
3. 不需要提前安装 Antigravity：项目缺失时后台「探测」会调 `onboardUser` 自动开通。

## 接入步骤

1. 后台 → 上游账号 → 新建：供应商选 **Antigravity（Google AI Pro）**，Base URL 保持默认
   （`https://daily-cloudcode-pa.googleapis.com`，失败会自动降级到 `cloudcode-pa`，与官方客户端
   daily → prod 的调用顺序一致）。
2. 账号操作菜单 → **去授权** → 用订阅那个 Google 账号登录并同意。
3. 浏览器会跳到 `http://localhost:8086/?state=...&code=...`，页面打不开是正常的：
   复制地址栏整条链接，粘回后台弹窗 → 完成授权。
4. 点「探测」应显示 `ok project=projects/... tier=...`；账号没有项目时会自动走开通长任务（约 5–30 秒）。
5. 点「拉取模型」，拿到 `gemini-*` / `claude-*` 列表。
6. Keys 页面建一个 Key 绑定这个账号，客户端按网关原有的 OpenAI / Anthropic 方式填。

## 命令行自检

```bash
.venv/bin/python scripts/antigravity_check.py            # 第一个 antigravity 账号
.venv/bin/python scripts/antigravity_check.py 3          # 指定账号 id
.venv/bin/python scripts/antigravity_check.py 3 --chat "你好" --stream
.venv/bin/python scripts/antigravity_check.py 3 --chat "你好" --model gemini-3-pro
```

脚本依次打印 token、`loadCodeAssist` 的项目/档位、模型数量、5h/周额度窗口，
失败时打印上游原始报文，用来快速区分「协议变了」「没额度」「授权失效」。

## 协议要点（改代码前先看）

- **鉴权与头**：只有 `Authorization: Bearer <token>`、`Content-Type`、`User-Agent` 三个头。
  UA 必须形如
  `antigravity/cli/1.5.18 (aidev_client; os_type=linux; arch=amd64; cl=1030252320; auth_method=consumer)`，
  写错了可能被判定为非官方客户端。
- **信封**：`{model, project, requestId, requestType:"agent", userAgent:"antigravity", request{contents,...}}`，
  `request.sessionId` 用首条用户文本的哈希生成，保持多轮稳定。
- **System prompt**：`gemini-3*` / `claude*` 会把 Antigravity 身份提示词 + ignore 标记拼在你的 system 前面，
  这是官方客户端行为；不拼的话 agent 模型表现会飘。空白 text block 会替换成 `.`（Claude 后端不接受空块）。
- **末轮**：请求不能以 model 回合结尾；以 assistant 正文结尾时自动补一句 continue，
  以未完成的 `functionCall` 结尾时直接 400 让客户端先提交工具结果。
- **工具调用**：`functionCall` / `functionResponse` 都要带私有 `id`（Antigravity 转 Claude 时强校验）；
  多轮续接用占位签名 `thoughtSignature: "skip_thought_signature_validator"`，
  所以**不需要在本地缓存真实签名**，进程重启后工具轮也能继续。
- **思考**：`thinkingConfig.includeThoughts=true` 才会回传 thought parts；
  `gemini-3/4` 用 `thinkingLevel`，`gemini-2.5` 退回 `thinkingBudget:-1`。
  档位只由模型 ID 决定（如 `gemini-4-neon-high` → `high`），客户端 `reasoning_effort`
  不覆盖；未带档位的 ID 不下发 `thinkingLevel`，走上游默认档位。
- **假 429**：Antigravity 消费级端点会对 `systemInstruction` 里的 coding-agent 指纹
  返回裸 `429 RESOURCE_EXHAUSTED`（没有 `details` / `Retry-After`），和额度无关。
  常见触发：`tools.opencode.session_move`、`<system-conventions>` + RFC 2119 段、
  `You are Codex, an agent based on GPT-5.`。网关在 `_sanitize_system_instruction()`
  里做语义等价替换（如 `tools["opencode"].`），不要按额度问题排查。
- **maxOutputTokens**：只有 `claude-*` 模型接受，Gemini 侧传了会被上游忽略或报错。
- **非流式**：`claude-*`、`gemini-3-pro*`、`*flash-image*` 在 Antigravity 上只能走
  `streamGenerateContent`，非流式请求由网关内部消费 SSE 后合并。
- **流式**：`?alt=sse`，每行 `data: {"response": {...}}`；没有 `candidates` 的心跳帧直接丢弃，
  `FINISH_REASON_UNSPECIFIED` 不能当结束。空闲读超时按 300 秒算。
- **额度**：`retrieveUserQuotaSummary` 返回 `groups[].buckets[]`，`window` 为 `5h` / `weekly`，
  `remainingFraction` 才是百分比；接口不可用时退回模型自带 `quotaInfo`。
- **错误**：`google.rpc.Status`，`429 RESOURCE_EXHAUSTED` 会带 `quotaResetTimeStamp`，
  `403 TOS_VIOLATION` 表示账号被判定违规——这时不要重试。

## 排错对照

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `401` / 提示重新授权 | refresh token 失效（改密、撤销授权） | 后台重新「去授权」 |
| `403` + `TOS_VIOLATION` | Google 判定账号违规 | 立刻停用该账号，别继续请求 |
| `429` / 额度用尽 | 5 小时或周配额用完 | 等额度重置时间，或在 Antigravity 里买 AI 点数 |
| 探测一直 `project=-` | 账号没有开通资格（地区/年龄/Workspace） | 看 `loadCodeAssist` 的 `ineligibleTiers` 原因码 |
| `400` + `tool_use.id` | 历史工具调用缺 id | 已自动补 `id`；若仍报错，检查客户端是否丢了 `tool_calls` |
| `400` + signature | 缺少思维签名 | 已用占位签名；若新模型不再接受，改 `THOUGHT_SIGNATURE_SENTINEL` |
| 非流式返回空 | 该模型只支持流式 | 已自动改流式合并；若仍为空，先用自检脚本 `--chat` 复现 |
| 模型列表为空 | `fetchAvailableModels` 被拒 | 先确认探测通过，再看列表接口的原始响应 |
| 授权页报 `invalid_client` | 客户端凭据被 Google 下线 | 更新 `GEMINI_OAUTH_CLIENT_ID` / `GEMINI_OAUTH_CLIENT_SECRET` |
| 提示「未配置 GEMINI_OAUTH_CLIENT_ID」 | 没注入凭据 | 按文档第 0 步补齐环境变量并重启后端 |

## 与「官方 API Key」方案的区别

| | Antigravity 逆向 | AI Studio API Key |
| --- | --- | --- |
| 花钱 | 不额外花钱，吃订阅额度 | 吃 $10/月 Cloud 抵免，超额自付 |
| 合规 | 违反条款，有封号风险 | 官方支持 |
| 稳定 | 上游随时改，需要跟维护 | 稳定 |
| 接入方式 | 本功能的 OAuth 账号 | 供应商选「通用 OpenAI」，Base URL 填 `https://generativelanguage.googleapis.com/v1beta/openai` |

两种账号可以同时存在，Key 绑多账号时按顺序兜底。
