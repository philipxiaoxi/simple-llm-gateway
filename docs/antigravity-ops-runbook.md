# Google AI Pro / Ultra：额度排查

| 现象 | 处理 |
| --- | --- |
| 没有可用凭证，或授权已失效 | 在账号菜单选择「去授权」，再刷新额度。 |
| 找不到 Antigravity 项目 | 在官方 Antigravity 客户端登录该账号并完成初始化。 |
| 额度查询返回上游错误 | 查看账号详情「额度」中的错误信息。检查授权状态及网关到 Google 的网络。 |
| 旧 API Key 无法调用 | 在「API Key」编辑绑定，选择提供模型服务的上游账号。Antigravity 只读账号不参与路由。 |

旧账号及授权不需要重新创建。刷新周期由 `QUOTA_REFRESH_INTERVAL_SECONDS` 控制，可在账号页手动刷新。
