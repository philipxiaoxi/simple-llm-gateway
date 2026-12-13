"""Google AI Pro / Ultra：只读取已授权账号的额度。"""

from __future__ import annotations

from sqlalchemy.orm import object_session

from app.models import UpstreamAccount
from app.providers.base import Provider, QuotaItem, QuotaView
from app.services import gemini_oauth


class AntigravityProvider(Provider):
    id = gemini_oauth.PROVIDER_ID
    label = "Antigravity（Google AI Pro / Ultra · 仅额度）"
    auth_type = "oauth"
    default_base_url = "https://daily-cloudcode-pa.googleapis.com"
    quota_only = True

    async def load_quota(self, account: UpstreamAccount, token: str) -> QuotaView:
        session = object_session(account)
        if session is not None and account.oauth_token is not None:
            try:
                token = await gemini_oauth.refresh_if_needed(session, account)
            except ValueError as error:
                return QuotaView(ok=False, message=str(error)[:300])

        bases = gemini_oauth.candidate_bases(account)
        last_error: Exception | None = None
        project = None
        for base in bases:
            try:
                project = await gemini_oauth.resolve_project(account, token, base)
                if project:
                    break
            except Exception as error:
                last_error = error
        if not project:
            message = str(last_error)[:300] if last_error else "未找到 Antigravity 项目，请先在官方客户端完成初始化"
            return QuotaView(ok=False, message=message)

        windows = []
        for base in bases:
            try:
                summary = await gemini_oauth.fetch_quota_summary(token, project, base)
                windows = gemini_oauth.parse_quota_windows(summary)
                if windows:
                    break
            except Exception as error:
                last_error = error
        if not windows:
            # 摘要不可用时，只读取模型元数据中的额度，不导入模型目录。
            for base in bases:
                try:
                    payload = await gemini_oauth.fetch_available_models(token, project, base)
                    fraction, reset = gemini_oauth.parse_model_quota(payload)
                    if fraction is not None:
                        windows = [{"label": "模型额度", "fraction": fraction, "reset": reset}]
                        break
                except Exception as error:
                    last_error = error
        if not windows:
            return QuotaView(ok=False, message=str(last_error)[:300] if last_error else "没有解析到额度")

        items = []
        for window in windows:
            used = (1 - float(window["fraction"])) * 100
            items.append(QuotaItem(label=window["label"], type="progress", value=round(used, 1)))
            if reset := window.get("reset"):
                items.append(QuotaItem(label=window["label"], type="text", value=f"重置时间：{reset}"))
        return QuotaView(ok=True, items=items)
