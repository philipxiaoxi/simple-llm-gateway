<div align="center">
  <h1>AI一体化服务平台</h1>
  <p>自建AI一体化服务平台：对外提供 OpenAI / Anthropic 协议，把请求转到 OpenCode Go、Grok（xAI OAuth）、DeepSeek 或智谱（GLM）；后台可管理本地 Agent Skills</p>
  <p>
    <a href="#-功能特性">功能特性</a> •
    <a href="#快速开始">快速开始</a> •
    <a href="#客户端怎么填">客户端</a> •
    <a href="#技术栈">技术栈</a> •
    <a href="#项目结构">项目结构</a>
  </p>
  <p>
    <img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=fff" alt="FastAPI">
    <img src="https://img.shields.io/badge/React-61DAFB?logo=react&logoColor=000" alt="React">
    <img src="https://img.shields.io/badge/Vite-646CFF?logo=vite&logoColor=fff" alt="Vite">
    <img src="https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=fff" alt="SQLite">
    <img src="https://img.shields.io/badge/LiteLLM-1a1a2e?logo=openai&logoColor=fff" alt="LiteLLM">
    <img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT">
  </p>
</div>

## ✨ 功能特性

- **双协议网关**: 同时提供 OpenAI 与 Anthropic 接口，一份 Key 两种填法
- **多上游账号**: OpenCode Go、Grok（xAI OAuth）、DeepSeek、智谱（GLM 按量计费，支持额度查询），以及通用 OpenAI / 官方 Anthropic
- **Google AI Pro / Ultra 额度**: Antigravity 账号仅供后台读取和展示额度，不能绑定网关 API Key 或用于模型调用。已有绑定不再参与路由，其他已绑定上游仍可用。见 [授权与额度说明](docs/antigravity-oauth.md)。
- **Antigravity 用量采集**: 在电脑上运行只读本地会话日志的采集脚本，通过账号专属令牌把 Antigravity 客户端产生的模型调用次数与 Token 幂等导入请求日志，与网关流量合并统计；只上报用量元数据，不上传对话内容。
- **管理后台**: 探测上游是否可用、查询额度、拉取模型列表
- **一键导入**: 分享页按 Key 查询归属，支持 CC Switch 导入
- **网关代理**: 可将受限网络中的固定上游地址安全地反向接入 Gateway
- **Skills 仓库**: 上传符合 `SKILL.md` 规范的目录 / zip / tar，按分类浏览、编辑元数据并下载
- **MCP 广场**: 独立 MCP Key、能力白名单、知识库（文本分块 + 向量/全文检索），REST `/v1/capabilities` 与 MCP `/mcp` 双协议
- **Pexafy 图片搜索**: 在 MCP 广场配置 Pexafy API Key，并为 MCP Key 授权 `pexafy`。支持语义搜索、以图搜图、图片详情、相似图片与筛选条件。`pexafy_download_photo` 由网关转存素材并返回 15 分钟签名下载链接，供 PPT 等客户端直接下载；请设置客户端可访问的 `APP_BASE_URL`。
- **图表生成**: MCP `diagram` 能力，提交 Archify 类型化 JSON 渲染为自包含交互式 HTML，发布为可回滚、可令牌保护的图表站点（渲染子进程需 Node.js）
- **参考图库**: 人像 / 姿势 / 服装 / 手绘参考图目录，元数据与图片由后端缓存，浏览器只访问本站代理
- **资讯上报**: Agent 经 MCP / REST 上送资讯，入库即精选公开；管理端可回溯上报历史
- **模型测速**: 后台一键测速，按分组对比模型；速度排行榜只统计最近 30 天，支持导出 CSV 历史
- **安全中心**: 登录审计、异常请求标记（认证失败风暴、限速触发等）、前端埋点、网关限速与 `security.txt`
- **多管理员与角色**: 管理员账号与角色权限码分离，可按资源精细授权；登录审计全量留痕
- **AI 管理助手**: 管理端内置对话助手，可检索平台管理 API 并代为执行日常操作
- **抖音下载**: 解析抖音分享文案/直链，转存视频与图集并返回稳定下载地址；解析统一走 TikHub 托管 API，本地不装解析依赖
- **资讯收集**: 把 Telegram 等公开渠道的内容采集进本地库，以小红书式瀑布流浏览；纯文字内容用 CSS 生成封面，图文/视频/文字三类统一展示
- **手机语音输入**: 手机按住说话 → 阿里云实时识别边说边出字 → AI 纠错原地替换 → 自动填进电脑输入框，全链路日志可查

## 环境要求

- Python 3.11
- Node 20+
- 可选：Docker

## 快速开始

### 1. 配置环境变量

```bash
cp .env.example .env
# 必须改 APP_SECRET_KEY 和 ADMIN_PASSWORD，沿用示例值会拒绝启动
```

| 变量 | 说明 |
|------|------|
| `APP_SECRET_KEY` | JWT 和密钥加密主密钥。丢了旧 Key 全部解不开 |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | 仅空库第一次种管理员 |
| `DATABASE_PATH` | SQLite 路径，默认 `data/gateway.db` |
| `REQUEST_CONTENT_PATH` | 正文归档独立 SQLite 路径，默认与主库同目录，如 `gateway.request-content.db` |
| `REQUEST_CONTENT_CAPTURE_ENABLED` | 默认 `true`，按 API Key 的正文采集开关异步保存新正文；显式设为 `false` 可全局关闭 |
| `REQUEST_CONTENT_RETENTION_DAYS` | 新采集正文的保留天数，默认 7 天；历史迁移归档单独保留 |
| `APP_BASE_URL` | 管理端根地址；自定义 OAuth 应用回调成功后会回到这里 |
| `REQUEST_TIMEOUT_SECONDS` | 默认 120 |
| `QUOTA_REFRESH_INTERVAL_SECONDS` | 上游额度自动刷新间隔，默认 3600（1 小时） |
| `QUOTA_TIMEOUT_SECONDS` | 额度查询超时，默认 20；连接阶段最多 5 秒，上游不可达时快速失败 |
| `XAI_OAUTH_CLIENT_ID` | Grok OAuth 客户端，可覆盖默认值 |
| `SKILLS_PATH` | Skills 文件目录。默认与数据库同级的 `skills/`（例如 `data/skills`） |
| `DASHBOARD_STATS_REFRESH_SECONDS` | 概览图表落库刷新间隔，默认 1800 秒；请求只读快照 |
| `ADMIN_JOBS_CACHE_SECONDS` | 定时任务面板快照缓存秒数，默认 1800（30 分钟）；0 关闭 |
| `AIHOT_LEADERBOARD_DATA_URL` | 模型榜数据源，默认使用官方 Markdown `https://aihot.news/leaderboard.md`；原官方 `.data` 地址会自动迁移 |
| `AIHOT_LEADERBOARD_PUBLIC_ENABLED` | 默认 `false`，榜单仅在管理端展示。开启公开转载前，请按 [AIHOT 使用条款](https://aihot.news/terms) 取得所需书面授权 |


### 2. 启动后端

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt
./scripts/dev-backend.sh
```

### 3. 启动前端

```bash
cd frontend
npm install
npm run dev
```

浏览器打开 http://127.0.0.1:5173 ，用 `.env` 里的管理员账号登录。

### 4. 迁移旧 API Key 绑定

多账号绑定功能上线前，旧版本只在 `api_keys.account_id` 中保存一个上游账号。升级后可执行：

```bash
./.venv/bin/python scripts/migrate_key_accounts.py
```

脚本会把尚未迁移的旧绑定写入 `api_key_accounts`，逐条输出 Key 和账号名称，重复执行不会重复写入。旧版本没有保存其它账号绑定，因此无法自动恢复历史上的多个账号；需要在后台 API Key 页面手动编辑并添加其它账号。

### 5. 迁移历史请求正文

Docker 默认把正文归档写到 `/data/gateway.request-content.db`，与主库共用持久化挂载。挂载目录需允许容器创建 SQLite 文件及其 `-wal`、`-shm` 文件。自定义 `REQUEST_CONTENT_PATH` 时也应使用可写的持久化挂载。日志迁移卡片会分别显示采集超限、队列满和归档写入故障；长请求超限时尽量保留本轮回复和最近消息。

升级后主库继续记录用量、状态、耗时和轮次，新正文默认异步写入独立库。迁移完成前，日志详情合并独立库的新消息和主库的旧消息；同一字段有新旧值时优先展示新值。管理员可在「请求记录 → 日志内容迁移」启动全量迁移，查看进度和估时，并暂停或按断点继续。启动应用不会启动全量迁移。迁移期间用单个网关进程，尽量在低峰期执行，并保证归档目录所在卷有充足空间。迁移检查点存放在归档库旁的 `.migration.json` 文件，备份时随归档库一起保留。

迁移会复制并逐项校验旧消息、旧请求和响应正文、思考以及脱敏请求头。完成后详情从归档库读取。管理员确认主库、归档库和迁移检查点已有可恢复的备份后，可另行启动「清理主库旧正文」。清理仅处理已归档且逐批比对一致的副本，保留请求元数据和用量；建议低峰期运行，不要同时替换数据库文件。页面显示主库当前可复用空间，实际缩小主库文件需要另排维护窗口。队列饱和或归档写入失败时允许丢弃新采集正文。工具续轮只依赖进程内短期状态，重启后客户端应随请求带回续轮需要的思考内容。

## 客户端怎么填

把下面的 `https://你的站` 换成网关地址，Key 在后台「API Key」页生成。

```text
# OpenCode / Cursor / 普通 OpenAI SDK
base_url = https://你的站/v1
api_key  = sk-xxx

# Claude Code
ANTHROPIC_BASE_URL=https://你的站
ANTHROPIC_AUTH_TOKEN=sk-xxx
# 或
ANTHROPIC_BASE_URL=https://你的站/anthropic

# Grok CLI
base_url = https://你的站/v1
```

创建 Key 时必须选一个上游账号，这把 Key 只会打到那个账号。

## 上游模型列表

账号卡片里点「获取模型」从上游 `/models` 拉取并入库。

- 上游 `/models` 经常漏掉向量等模型，可用「添加模型」手工补录，列表里标记为「自定义」。
- 手工补录的模型和手改过的能力（窗口、思考、模态）在下次刷新时都会保留。
- 手工添加的模型可在能力弹窗里删除；上游模型用启用开关隐藏，刷新时会按上游状态更新。

## 模型测速

管理后台「测速」页对流式回复计时，比较各账号 / 模型的出字速度：

- **分组管理**：把常用的「账号 + 模型」组合保存为分组，一键重测整组。
- **速度排行榜**：只统计最近 30 天的测速结果，避免过旧数据长期占据排名。
- **历史与导出**：测速记录保留历史，可导出 CSV。
- 单次测速超过 60 秒按超时记失败，避免长尾请求拖住页面。

## MCP 广场与知识库

内置的 DeepSeek 语音识别（`deepseek_asr`）、语音合成（`deepseek_tts`）和 OCR（`deepseek_ocr`）复用 DeepSeek 网页工具的上游账号绑定，但分别在 MCP Key 中授权。ASR/OCR 通过标准 Base64 传入完整文件，平台上限 8 MiB；TTS 支持整段合成，返回 WAV 或 PCM 的 Base64，不代理 WebSocket 流式合成。详见对应 Key 的接入说明。

「DeepSeek 网页搜索」是内置能力。进入 MCP 广场选择一个已启用、已配置密钥的 DeepSeek 上游账号，再为 MCP Key 授权此能力，即可调用 `deepseek_search` 和 `deepseek_fetch`。工具请求发送到 DeepSeek 官方 API，沿用该账号的密钥，不使用账号自定义的 Base URL；成功且有结果的请求按 DeepSeek 工具 API 规则计费。

独立部署的工具也可以通过 [外部 MCP SDK](docs/external-mcp/quickstart.md) 主动注册。注册后在 MCP Key 中授权，即可共用平台的 MCP、REST 和接入说明。

管理后台「MCP 广场」提供能力目录、知识库、**独立 MCP Key**（与聊天 `sk-` 分离）和调用记录。

1. 在「MCP Key」创建密钥，勾选 `knowledge` 等能力；密钥前缀 `mcp-`，创建后可在列表点「查看」再次获取并复制完整密钥。
2. 在「知识库」建库并粘贴/上传纯文本，或选择整个目录批量入库。文本文件直接入库；Word、PDF、Excel、PPT、HTML 先转成 Markdown 再入库。图片和压缩包仍跳过。每个文件一个采集任务，系统分块后写入 SQLite FTS5 + Chroma。
3. 向量化默认走 OpenAI 兼容 embeddings（见 `.env` 的 `MCP_EMBEDDING_*`）；未配置时使用本地 Fake embedding（仅适合开发）。
4. 访问范围：`public` 对所有 Key 可见，`restricted` 只对白名单内的 MCP Key 可见，`private` 仅管理端可见。
5. 更换 embedding 模型或维度会把已有文档标记为失效（`stale`），用「重建向量」按需或全量重建，避免新旧向量混用。
6. 每日自动清理已结束的采集任务、调用日志和残留原文，天数见 `MCP_*_RETENTION_DAYS`。
7. 「调用记录」按能力、Key、成功/失败和关键词筛选，支持分页，错误信息完整展示。
8. 下游调用：

```bash
# REST
curl -s https://你的站/v1/capabilities/knowledge/search \
  -H "Authorization: Bearer mcp-xxx" \
  -H "Content-Type: application/json" \
  -d '{"kb_id":"<id>","query":"关键词","mode":"hybrid","top_k":5}'

# MCP Streamable HTTP
# URL: https://你的站/mcp
# Header: Authorization: Bearer mcp-xxx
# tools: knowledge_list, knowledge_search
#        docparse_convert, docparse_job, docparse_result
#        site_deploy, site_list, site_status, site_rollback, site_delete, site_access
#        douyin_parse, douyin_job, douyin_result, douyin_list
#        diagram_schema, diagram_create, diagram_list, diagram_status,
#        diagram_get_source, diagram_update, diagram_rollback,
#        diagram_access, diagram_access_info, diagram_delete
#        pexafy_search, pexafy_similar, pexafy_photo, pexafy_download_photo, ...
#        info_report, info_report_batch, info_report_config
```

文档转换在 MCP 广场「文档转 Markdown」页上传预览。MCP Key 勾选 `docparse` 后，可走 REST `POST /v1/capabilities/docparse/jobs`（multipart 字段 `file`）或 MCP 工具 `docparse_convert`。Docker 部署随镜像安装 `markitdown`，文件落在数据卷 `/data/docparse`。旧版 `.doc/.xls/.ppt` 需要镜像外另行提供 LibreOffice。

站点部署在 MCP 广场「站点部署」页使用：上传前端构建产物 `.zip`，系统安全解包为不可变版本并生成 `/sites/{slug}/` 预览地址，支持一键回滚与访问令牌保护。slug 必须语义化（如 `spending-report`、`hello-site`），不要用 `site` / `site-2` / `demo`；首次部署和更新同一地址都要传同一个 slug，`name` 只是显示名。重复内容按归一去重摘要识别并复用版本。管理端与 REST（`POST /v1/sites`）为异步部署，返回 `unpacking` 状态后轮询版本接口；MCP Key 勾选 `site` 后可用 `site_deploy`、`site_list`、`site_status`、`site_rollback`、`site_delete`、`site_access`。文件落在数据卷 `/data/sites`，配置项见 `.env` 的 `SITE_*`。

抖音下载在 MCP 广场「抖音视频下载」页使用：粘贴分享文案或直链（如 `https://v.douyin.com/xxxx/`），系统解析作品并把视频/图集转存到数据卷，生成 `/v1/douyin/media/{media_id}` 稳定下载地址（带签名令牌，可直接分享）。解析统一走 TikHub 托管解析 API（同页「TikHub 解析 API」区填 Base URL 与 API Key，Key 加密存储；也可用环境变量 `DOUYIN_TIKHUB_BASE_URL` / `DOUYIN_TIKHUB_API_KEY` 兜底）。抖音对服务端请求有 WAF/签名拦截，平台侧反爬由 TikHub 处理，本地不再安装任何解析依赖。MCP Key 勾选 `douyin` 后可用工具 `douyin_parse`、`douyin_job`、`douyin_result`、`douyin_list`，REST 前缀为 `/v1/douyin`。文件落在数据卷 `/data/douyin`，配置项见 `.env` 的 `DOUYIN_*`。仅限个人合规留存，请自行确认作品使用授权。

图片 / 视频生成支持多家供应商，在「图片生成 / 视频生成」页的生成配置里逐家填 Base URL 与 API Key（加密存储），并可设置默认模型与「自定义模型」。已内置 **Grsai（gsai）** 与 **RightAPI（rightapi）**：gsai 支持图片 + 视频，RightAPI 走 `/draw` 异步绘图接口、只有图片。目录里模型按供应商分组，同名模型（如两家都有的 `nano-banana-2`）用 `provider:model` 区分，互不覆盖。要接入新的供应商只需在 `backend/app/generation/providers/` 下新增一个文件（`registry` 自动发现，前端表单由模型目录驱动，无需改前端），完整约定与适配器模板见 [docs/generation-providers.md](docs/generation-providers.md)。

图表生成在 MCP 广场「图表生成」页使用：MCP Key 勾选 `diagram` 后，先调 `diagram_schema` 读取 Archify source 格式与示例，再调 `diagram_create` 提交类型化 JSON 源，渲染为自包含交互式 HTML 并发布为图表站点（与站点部署共用版本/回滚/访问令牌机制）。编辑图表 = 用相同 slug 再次 `diagram_create` 追加新版本，可用 `diagram_rollback` 回滚。渲染由内置 Archify Node CLI 以子进程完成，运行环境需安装 Node.js，参数见 `.env` 的 `DIAGRAM_*`。REST 前缀为 `/v1/diagrams`。

参考图库在 MCP 广场「参考图库」页使用：内置人像（`portraits`）、姿势（`poses`）、服装（`costumes`）、手绘（`handdraws`）四类目录，元数据与图片由后端缓存（来源可在 `.env` 的 `REFERENCES_SOURCE_BASE` 覆盖，支持 CDN 前缀加速），浏览器只访问本站代理地址。可上传自有参考资产并打标签，参数见 `.env` 的 `REFERENCES_*`。

托管会改写 HTML/CSS 里以 `/` 开头的根绝对资源路径（如 Vite 默认产物的 `/assets/index-*.js`），并在 `<head>` 注入 `<base>`，因此 `base: '/'` 的构建产物无需改动即可预览；`base: './'` 同样兼容。平台 Service Worker 的导航兜底已排除 `/sites/`，已安装 PWA 的浏览器不会把预览地址劫持成管理端外壳。

「接入说明」页是按 MCP Key 生成的**接入中心**：选择 Key 后只展示其已授权能力，可一键复制适配 MCP 或「Skill + REST」的 AI 提示词、通用 MCP 客户端 JSON 与密钥。MCP Key 列表每行有「接入」按钮直达对应 Key。

`mode=hybrid` 用 RRF 融合全文与向量结果（无需归一化两路分数），在 embedding 不可用时自动降级全文并返回 `degraded=true`；`mode=vector` 失败则明确报错。搜索支持 `kb_id` 单库或 `kb_ids` 跨库。

## Skills 管理

后台「Skills」页是本地 Agent Skills 仓库，参考 [SkillHot](https://skillhot.savs-ai.com/) 的分类与卡片浏览，但文件保存在本机，不爬取 GitHub。

每个 Skill 必须是一个目录，根目录有 `SKILL.md`，并带 YAML frontmatter（至少 `name`、`description`）。支持：

- 上传单个 zip / tar / tar.gz
- 上传整个目录（浏览器会带上相对路径）
- 一次导入合集压缩包里的多个 Skill
- 按分类筛选、搜索、编辑名称/分类/描述
- 下载整个 Skill 为 zip，或单独下载某个文件
- 复制 Claude Code 安装指令：生成默认 1 小时有效的下载链接，连同安装步骤一起复制给 AI 一键安装
- 复制上传指令：生成默认 1 小时有效的上传链接，交给 AI 打包本机各 Agent skills 目录并上传；入库名称自动加 `【ai】-时间戳` 前缀
- Skills 组合：将已入库 Skill 编成组合包，支持成员增删、整包 zip 下载（每个 Skill 一个顶层目录）与复制安装指令

文件默认写在与数据库同级的 `skills/`（Docker 下即 `/data/skills`，已被 `./data` 卷覆盖）。可用 `SKILLS_PATH` 改路径。单次上传上限 20MB，解压后 40MB / 400 个文件。

## 资讯收集

管理端「资讯收集」是独立功能（**不在 MCP 广场**，只走管理员登录）：把公开渠道的内容采集进本地库，以小红书式瀑布流浏览，图文 / 视频 / 纯文字三类统一展示。v1 支持 Telegram 公开频道。

1. 在「资讯收集 → 渠道管理」粘贴 `https://t.me/xxx` 或 `@xxx`，预览确认频道信息后保存。保存即回填最近 30 条，之后按渠道自身间隔（默认 30 分钟）用 `after` 游标**增量**拉取，只取比上次更新的消息；连续失败按指数退避重试。
2. 一条内容必须有文本或媒体其一，否则丢弃；`(渠道, 消息 ID)` 唯一，重复采集幂等。
3. 媒体（图片、视频及其封面）在采集时**转存到本地数据卷**：Telegram 的 `cdn4.telesco.pe` 直链带签名且会过期，不能作为稳定地址。落盘时用 Pillow 探测真实宽高写库，供瀑布流精确占位、避免图片加载时抖动。
4. 浏览页支持按渠道、类型（图文 / 视频 / 纯文字）、收藏、关键词筛选与最新 / 最早排序，游标分页 + 无限滚动；详情浮层提供多图轮播、视频播放、原文、表情回应与链接预览。
5. **纯文字封面**：没有媒体的内容统一用「引言」版式，由稳定种子 `cover_seed` 推导配色（6 套）与比例（3:4 / 1:1 / 4:5），**纯 CSS 生成**，零请求零存储；同一内容在任何设备刷新都是同一张封面。正文里真的有 `#话题` 时，会在页脚上方追加一行标签；没有就不占位置。
6. 解析走 TikHub 托管 API，**凭据与抖音下载共用**（一个账号一个 token）：默认读抖音设置页里加密存储的那份，「资讯收集」页只展示状态并提示；也可用 `INFO_TIKHUB_BASE_URL` / `INFO_TIKHUB_API_KEY` 环境变量兜底。
7. 媒体地址用签名令牌（`/api/admin/info/media/{id}?token=...`，默认 12 小时有效），浏览器 `<img>` / `<video>` 无需额外请求头；文件落在数据卷 `/data/info`，配置项见 `.env` 的 `INFO_*`。

> 只支持**公开频道**（需要 username），私密频道取不到。视频封面用的是 Telegram 返回的缩略图（约 320px），会比图片条目略糊。仅限个人合规留存，请自行确认内容使用授权。

### 资讯上报

除了从 Telegram 采集，Agent 也可以主动上送内容：MCP Key 勾选 `info` 能力后，经 MCP 工具或 REST 前缀 `/v1/info/report` 上报，**入库即精选公开**。总开关 `INFO_REPORT_ENABLED`（关闭后所有上报返回 503）；正文 / 标题长度、单文件与批量条数、每 Key 限速等参数见 `.env` 的 `INFO_REPORT_*`。管理端「资讯上报」页可回溯所有上送记录。

## 手机语音输入 → 电脑输入框

把手机当麦克风：按住说话 → 阿里云实时语音识别边说边出字 → AI 纠错 → 自动填进电脑的输入框。
设计文档见 [`docs/voice-input/`](docs/voice-input/)。

### 1. 配置

`.env` 里加两项（其余可选，见 `.env.example`）：

```bash
ALIYUN_DASHSCOPE_API_KEY=sk-ws-xxxxxxxx        # 阿里云百炼实时语音识别 Key，只存服务端
VOICE_DESKTOP_TOKEN=一段随机的长字符串          # 桌面客户端共享令牌
```

自检阿里云连通性（不产生真实识别内容）：

```bash
ALIYUN_DASHSCOPE_API_KEY=sk-ws-xxx ./.venv/bin/python scripts/voice_asr_probe.py
# 加 --audio 你的16k单声道.wav 可验证真实转写效果
```

### 2. 后台建房间

管理后台 →「语音房」→ 新建房间。可配置：

- **识别模型**：默认 `qwen-audio-3.0-asr-flash-streaming`，可换 `fun-asr-realtime` / `paraformer-realtime-v2`
- **自动删除语气词**：默认开。实测关掉后 ASR 一个「嗯/那个/就是说」都不会删
- **AI 纠错档位**：`关闭` / `只纠错`（默认）/ `允许改写`。纠错用本站的上游账号与模型，可先点「试跑」看效果
- **房间口令**：可选，手机加入时需要

### 3. 手机加入

手机浏览器打开 `https://你的站/voice/join`，输入房间码（或扫码/点带 `?code=` 的链接）。

> **麦克风要求安全上下文**：必须 HTTPS，或本机 `localhost` / `127.0.0.1` 访问。HTTP 的局域网 IP 打不开麦克风。

按住底部按钮说话，实时出字；上滑可取消；松手后 AI 纠错会在原句上**原地替换**。

### 4. 电脑端

```bash
cd voice-desktop
npm install
node src/index.js --init     # 交互式生成 ~/.llm-gateway-voice.json
node src/index.js
```

在后台房间页点「复制电脑端配置」，粘贴到 `~/.llm-gateway-voice.json` 即可。

首次运行需要给终端**辅助功能权限**：系统设置 → 隐私与安全性 → 辅助功能 → 勾选你的终端，
并允许「想要控制 System Events」的弹窗。**默认不注入**，按 `i` 进入插入模式后才会写入输入框
（防止误注入）。按 `s` 看状态，`q` 退出。

### 5. 日志

后台房间页有四个 Tab：实时 / 配置 / 识别日志 / 事件时间线。每次说话都会记录：

| 记录内容 | 位置 |
|---|---|
| ASR 原始文本 | 识别日志 `原文` 列、事件 `识别完成` |
| AI 纠错后文本 | 识别日志 `AI 纠错后` 列、事件 `纠错完成` |
| 纠错状态与耗时 | 识别日志 `状态`/`耗时` 列（含「被判定过度改写」） |
| 下发给几台电脑 | 识别日志 `下发` 列、事件 `下发文本` |
| 电脑是否已上屏 | 识别日志 `回执` 列、事件 `电脑已上屏` |
| 加入/离开、录音起止、放弃替换、注入失败 | 事件时间线 |

### 排错

| 现象 | 原因 |
|---|---|
| 手机页面提示「需要 HTTPS」 | 麦克风只在安全上下文可用 |
| 手机提示「识别服务不可用」 | 服务端没配 `ALIYUN_DASHSCOPE_API_KEY` 或 Key 无效 |
| 文字记录了但电脑没上屏 | 电脑端没连上，或没按 `i` 进入插入模式；看事件时间线的 `放弃替换`/`注入失败` |
| 纠错一直「无需修改」 | 正常。ASR 开了去语气词后原文往往已经干净，这一跳只在真有错字时才动手 |
| 纠错报「token 预算被推理过程耗尽」 | 换了推理型模型，调大 `VOICE_POLISH_MAX_TOKENS` 或换非推理模型 |
| 电脑端报「发生权限违例 (-10004)」 | 终端没有辅助功能/自动化权限，见上面第 4 节的授权步骤；授权后必须**重启终端** |
| 极短句（如「你好你好」）没被纠错 | 过度改写保护：只能改 5 个字时删 2 个字就超过 40% 编辑距离阈值，系统选择保留原文 |

> 上游模型怎么选：推理型模型（如 `deepseek-v4-*`）会先把 token 花在思考上，长句纠错约 1~2.5s；
> 想要更快可以换成非推理的小模型。后台房间配置页的「试跑纠错」会显示输入、输出和耗时，方便对比。

## 生产部署

```bash
cp .env.example .env
cp docker-compose.yml.example docker-compose.yml
docker compose up --build
```

打开 http://127.0.0.1:8000

镜像会先构建前端 `dist`，再由 FastAPI 同源托管页面和接口。

MCP 广场与知识库相关的容器注意事项：

- 数据都落在 `./data` 卷：`gateway.db`、向量库 `/data/chroma`、采集任务原文 `/data/knowledge_jobs`。`MCP_CHROMA_PATH` 留空即用 `/data/chroma`；配置成相对路径时按数据库所在目录解析，不会落到容器 WORKDIR。
- Chroma 的匿名遥测已在代码里关闭（`PersistentClient(settings=Settings(anonymized_telemetry=False))`），容器不会外呼 posthog。
- 向量检索需要真实 embeddings，在 `.env` 配置 `MCP_EMBEDDING_BASE_URL` / `MCP_EMBEDDING_API_KEY` / `MCP_EMBEDDING_MODEL`；未配置会退回本地 Fake embedding，只适合开发。
- 采集任务的 worker 与 Chroma 都是进程内组件，保持单进程运行（默认 `CMD` 不带 `--workers`）；加 `--workers` 会导致多套 worker 抢任务并并发访问同一份 Chroma。
- MCP 客户端地址用 `/mcp`。`/mcp` 与 `/mcp/` 都会进入 MCP 服务；前置反向代理时需把这两条路径一并转发到后端。
- 升级时 `init_db()` 会自动给已有的 `gateway.db` 建表和加列，先备份 `./data` 即可。

> 语音输入用了 WebSocket。反向代理除了 `/agent/connect`，还要放行 `/api/voice/**` 与
> `/voice/**` 的 `Upgrade` / `Connection` 头，否则手机和电脑都连不上房间。

## 网关代理

Gateway 直接承载网关代理的 WSS 连接，不需要单独部署 Relay 容器。为网关设置随机的 `LOCAL_AGENT_TOKEN`，然后在能访问本地上游的机器上执行：

```bash
cd agent
npm install
cp config.example.json config.json
# 编辑 config.json：填写 Gateway 的 wss 地址、相同的 token 与固定上游 route
npm start
```

网关代理只会访问 `config.json` 中声明的 `targetBaseUrl`。在管理后台创建账号时，将上游地址填为 `http://127.0.0.1:8000/r/<route-id>/v1`；Docker 部署则填 `http://gateway:8000/r/<route-id>/v1`。账号的上游 Key 仍只保存在 Gateway。

## Antigravity 用量采集

Antigravity 客户端在本机消耗 Google AI Pro / Ultra 订阅额度，这部分调用不经过网关。用量采集端读取本机 Antigravity 会话日志，把调用次数与 Token 汇总后上报到网关，挂到对应的 Antigravity 上游账号下，与网关自身流量合并统计（不反向代理订阅流量）。

### 原理

- 数据来源：`%USERPROFILE%\.gemini\antigravity\brain\<对话ID>\.system_generated\logs\transcript.jsonl`。只读取带 `input_tokens` 的模型调用步骤，按 `(对话ID, 上海自然日, 模型)` 聚合为用量桶；`CHECKPOINT` 上下文压缩步骤记为 `antigravity-checkpoint`。
- 缓存命中的 Token 单独存为 `cache_read_tokens` 用于明细展示，同时按其他模型的口径计入 `prompt_tokens` / `total_tokens`（即 `input_tokens` 为非缓存输入，`prompt_tokens = input_tokens + cache_read_tokens`）。
- 每条桶记录有稳定 `external_id`，服务端按它幂等 upsert：重复上报不会重复计数，删除本地对话后服务端保留最后数值。
- 导入记录没有真实延迟，不计入概览的平均延迟、P95 和延迟直方图；历史日期导入后服务端会立即重算对应日聚合和概览快照。

### 在账号详情页生成令牌

1. 在「上游账号」打开一个 Antigravity 账号。
2. 在「本机采集端」卡片中点击「新建采集端」，输入名称（如「家里电脑」）。
3. 保存弹窗里的一次性令牌（`agy-...`）和一键安装命令；令牌只明文显示一次，关闭后无法再次查看。
4. 多台电脑或多 Google 账号可分别创建采集端，每个令牌绑定当前账号，采集端无需配置 `account_id`。

### 一键安装（Windows）

以普通当前用户运行 PowerShell（不需要管理员）：

```powershell
iwr https://你的站点/downloads/install-antigravity-collector.ps1 -OutFile $env:TEMP\agy.ps1; powershell -ExecutionPolicy Bypass -File $env:TEMP\agy.ps1 -Server https://你的站点 -Token agy-xxxx
```

安装脚本会下载采集脚本到 `%APPDATA%\agy-usage\`，写入 `config.json`，调用 `/api/usage/ingest/ping` 自检，首次执行 `--full` 回填历史数据，并注册计划任务 `AgyUsageCollector`（登录时触发且每 10 分钟运行，`pythonw.exe` 无窗口）。需本机安装 Python 3.9+。

### 手动运行

```powershell
python "$env:APPDATA\agy-usage\antigravity_usage_collector.py" --server https://你的站点 --token agy-xxxx --once
```

也支持 `--dry-run` 只打印本地汇总表、`--full` 强制重读全部会话、`--brain-dir` / `--state` 自定义目录，以及环境变量 `AGY_USAGE_SERVER` / `AGY_USAGE_TOKEN`。

### 卸载

```powershell
powershell -ExecutionPolicy Bypass -File "$env:APPDATA\agy-usage\install-antigravity-collector.ps1" -Uninstall
```

或重新下载安装脚本后加 `-Uninstall` 参数；卸载会删除计划任务 `AgyUsageCollector` 与 `%APPDATA%\agy-usage\` 目录，已导入到网关的请求记录会保留。

### 隐私说明

采集端只上报模型名、Token 数、起止时间与对话 ID；**不上传任何对话内容、提示词、回复正文或文件**。网关仅保存用于统计的用量元数据，记录页显示「导入」标记，不含对话内容。

## 安全中心

管理后台「安全中心」集中管理登录审计与请求安全：

- **登录审计**：记录每次登录的成功 / 失败、来源 IP 与归属地（归属地模板见 `.env` 的 `IP_GEO_URL`，留空只记 IP）；连续失败按来源 IP 锁定（默认 5 次 / 15 分钟窗口 / 锁 15 分钟），回环地址与 `SECURITY_LOGIN_WHITELIST` 内的 IP 豁免。
- **异常请求标记**：按「类型 + IP + 路径 + 状态码」指纹节流去重（默认 30 秒窗口），认证失败风暴等事件自动打标，事件默认保留 90 天。
- **网关限速**：`/mcp` 与 `/v1` 等网关路径按 API Key / MCP Key 限 RPM 与并发（默认 400 RPM / 200 并发），可在后台按 Key 覆盖；无有效 Key 的请求按来源 IP 再限一道，拖慢 Key 枚举。
- **前端埋点**：管理端行为埋点走独立通道，按来源限速；总开关 `SECURITY_AUDIT_ENABLED` / `SECURITY_BEACON_ENABLED` 可整体关闭。
- **security.txt**：配置 `SECURITY_CONTACT` 后对外提供 `/.well-known/security.txt`。

全部参数见 `.env.example` 的「安全中心」一段（`SECURITY_*`）。

## 管理员与角色

支持多个管理员账号与角色权限码分离：

- 「用户」页创建管理员、分配角色、设置各自登录后的默认页；密码有最小长度要求，并拒绝常见弱口令。
- 「角色」页按权限目录（资源 × 操作）精细授权，支持通配；内置超级管理员角色不可改。

## AI 管理助手

管理端内置站内 AI 助手（「助手」页）：先用一个上游账号 + 模型配置助手身份，之后即可直接对话。助手能检索并调用平台的管理 API，也能以当前登录账号的权限搜索、查看参数并调用 MCP 广场能力（`mcp_search` / `mcp_describe` / `mcp_call`），无需单独创建 MCP Key。会话历史可推断快捷建议；SSE 流式返回，带工具编排与错误提示。

## 项目结构

```
llm-gateway/
├── backend/                 # FastAPI 网关 + 管理 API
│   ├── app/
│   │   ├── providers/       # 上游供应商
│   │   ├── capabilities/    # 能力平面（MCP 广场：知识库、站点、抖音下载等）
│   │   ├── info/            # 资讯收集（独立功能：采集适配器、媒体转存、游标分页）
│   │   ├── routers/         # 管理、代理、分享、OAuth
│   │   └── services/        # 转发、探测、额度、凭证、后台循环
│   └── tests/
├── frontend/                # Vite + React 管理端
│   └── src/
│       ├── pages/           # 概览、账号、Key、Skills、资讯收集、记录审计
│       └── lib/             # API 封装
├── docs/                    # 设计文档（含 voice-input/ 语音输入方案）
├── voice-desktop/           # 电脑端注入客户端（Node.js）
├── agent/                   # 本地网络常驻 Node.js Agent
├── scripts/                 # 开发启动脚本
├── Dockerfile
└── docker-compose.yml.example
```

## 文档索引

深入设计文档都在 [`docs/`](docs/)：

| 文档 | 内容 |
|------|------|
| [tech-stack-guide.md](docs/tech-stack-guide.md) | 技术栈现状、引入判定条件与体积预算 |
| [generation-providers.md](docs/generation-providers.md) | 图片 / 视频生成供应商适配约定与模板 |
| [external-mcp/quickstart.md](docs/external-mcp/quickstart.md) | 外部服务主动注册为 MCP 能力 |
| [external-mcp-services.md](docs/external-mcp-services.md) | 外部 MCP 服务注册规范 |
| [antigravity-oauth.md](docs/antigravity-oauth.md) | Google AI Pro / Ultra 授权与额度查询 |
| [antigravity-ops-runbook.md](docs/antigravity-ops-runbook.md) | Google AI Pro / Ultra 额度排查 |
| [dashboard-charts.md](docs/dashboard-charts.md) | 概览图表设计与落库刷新 |
| [perf/README.md](docs/perf/README.md) | 性能基线与压测数据 |
| [github-push-runbook.md](docs/github-push-runbook.md) | 推送本仓库的操作手册 |
| [voice-input/](docs/voice-input/) | 语音输入全链路方案（协议参考、桌面客户端等） |

## 技术栈

| 层级 | 技术 |
|------|------|
| 前端框架 | React 19 + Vite 8 + TypeScript |
| 样式 | Tailwind CSS 4（CSS 变量主题令牌，深浅双主题） |
| UI 组件 | shadcn/ui（Radix + class-variance-authority） |
| 图标 / 动画 | lucide-react / motion + tw-animate-css |
| 数据请求 | TanStack Query |
| 图表 / 播放器 | ECharts（按需注册）/ xgplayer |
| 后端框架 | FastAPI + Pydantic + Uvicorn |
| 数据库 | SQLite (SQLAlchemy 2) |
| 协议转换 | LiteLLM |
| 认证 | JWT + bcrypt |
| 部署 | Docker Compose |

新增依赖前先看 [技术栈采用指南](./docs/tech-stack-guide.md)，其中记录了现状、引入判定条件与体积预算。

## 测试

```bash
source .venv/bin/activate
cd backend && pytest -q
```

## 许可证

[MIT](LICENSE)
