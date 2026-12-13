# Google AI Pro / Ultra：额度查询

Antigravity 账号仅用于后台读取和展示额度。已有账号、OAuth 授权和最近一次额度快照保留；历史 API Key 绑定不再参与模型路由，也不能新绑定这类账号。

1. 在网关服务端配置现有的 `GEMINI_OAUTH_CLIENT_ID` 和 `GEMINI_OAUTH_CLIENT_SECRET`。凭据只存服务端。
2. 在「上游账号」新增或打开已有的 Antigravity 账号。未授权时点「去授权」，按弹窗指示完成登录并粘贴回调地址。
3. 点「刷新额度」。账号详情显示已用百分比和重置时间；已授权的启用账号也参与定时刷新。

如果刷新提示没有 Antigravity 项目，先用该账号登录官方 Antigravity 客户端完成初始化。网关只读取已经存在的项目。

常见问题见 [额度排查](antigravity-ops-runbook.md)。
