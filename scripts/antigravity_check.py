"""自检 Antigravity（Google AI Pro）接入链路。

用法（项目根目录）：
    .venv/bin/python scripts/antigravity_check.py              # 取库里第一个 antigravity 账号
    .venv/bin/python scripts/antigravity_check.py 3            # 指定账号 id
    .venv/bin/python scripts/antigravity_check.py 3 --chat "你好"
    .venv/bin/python scripts/antigravity_check.py 3 --chat "你好" --stream

依次检查：refresh token → loadCodeAssist（项目/档位）→ 可选 onboardUser（无项目时）
→ fetchAvailableModels → retrieveUserQuotaSummary → 可选一次真实对话。
每步失败都打印上游原始报文；对照 docs/antigravity-oauth.md 的排错表判断是协议变了、
没额度，还是授权失效。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx
from sqlalchemy import select

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.config import get_settings  # noqa: E402
from app.db import get_session_factory, init_db  # noqa: E402
from app.models import UpstreamAccount  # noqa: E402
from app.providers.antigravity import AntigravityProvider  # noqa: E402
from app.services import gemini_oauth  # noqa: E402


def pick_account(session, account_id: int | None) -> UpstreamAccount:
    if account_id is not None:
        account = session.get(UpstreamAccount, account_id)
        if account is None:
            raise SystemExit(f"账号 {account_id} 不存在")
        return account
    account = session.scalar(
        select(UpstreamAccount).where(UpstreamAccount.provider == "antigravity").order_by(UpstreamAccount.id)
    )
    if account is None:
        raise SystemExit("库里没有 antigravity 账号，先在后台「上游账号」新建一个")
    return account


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("account_id", nargs="?", type=int, default=None)
    parser.add_argument("--chat", default=None, help="发一条对话验证协议转换")
    parser.add_argument("--stream", action="store_true", help="对话时用流式")
    parser.add_argument("--model", default=None, help="对话使用哪个模型，默认取列表第一个")
    args = parser.parse_args()

    settings = get_settings()
    print(f"client_id = {settings.gemini_oauth_client_id}")
    print(f"redirect  = {settings.gemini_oauth_redirect_uri}")
    print(f"base_url  = {settings.antigravity_base_url}（降级：{settings.antigravity_fallback_base_urls}）")
    print(f"user_agent= {settings.antigravity_user_agent}")

    init_db()
    session = get_session_factory()()
    try:
        account = pick_account(session, args.account_id)
        bases = gemini_oauth.candidate_bases(account)
        print(f"账号 #{account.id} {account.name}（{account.provider}），端点 {bases}")

        token = await gemini_oauth.refresh_if_needed(session, account)
        session.commit()
        print("[1/4] token 刷新成功")

        async with httpx.AsyncClient(timeout=httpx.Timeout(settings.request_timeout_seconds, connect=10)) as client:
            payload = await gemini_oauth.load_code_assist(token, bases[0], client=client)
        project = gemini_oauth.parse_project(payload)
        tier = gemini_oauth.parse_tier(payload)
        print(f"[2/4] loadCodeAssist 成功 project={project or '-'} tier={tier or '-'}")
        if not project:
            print("      没有项目，尝试 onboardUser（最多约 60 秒）...")
            project = await gemini_oauth.resolve_project(account, token, bases[0], allow_onboard=True)
            print(f"      onboard 结果 project={project or '-'}")
        if project:
            gemini_oauth.remember_project(account.id, project)

        models = await gemini_oauth.fetch_available_models(token, project, bases[0])
        entries = gemini_oauth.parse_available_models(models)
        print(f"[3/4] 可用模型 {len(entries)} 个")
        for entry in entries[:20]:
            print(f"  - {entry['id']}")
        if not entries:
            print("原始响应：")
            print(json.dumps(models, ensure_ascii=False)[:2000])

        if project:
            try:
                summary = await gemini_oauth.fetch_quota_summary(token, project, bases[0])
                windows = gemini_oauth.parse_quota_windows(summary)
                print("[4/4] 额度窗口：")
                for window in windows:
                    print(f"  - {window['label']}（{window['window']}）剩余 {window['fraction'] * 100:.1f}% 重置 {window['reset']}")
                if not windows:
                    print(json.dumps(summary, ensure_ascii=False)[:1500])
            except Exception as error:
                print(f"[4/4] 额度查询失败：{error}")

        if args.chat:
            provider = AntigravityProvider()
            model = args.model or (entries[0]["id"] if entries else "gemini-3-pro")
            print(f"对话模型：{model}")
            if args.stream:
                stream = await provider.complete(
                    account,
                    [{"role": "user", "content": args.chat}],
                    model,
                    True,
                    {},
                    token,
                )
                async for chunk in stream:
                    delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                    if delta.get("reasoning_content"):
                        print(delta["reasoning_content"], end="", flush=True)
                    if delta.get("content"):
                        print(delta["content"], end="", flush=True)
                print()
            else:
                result = await provider.complete(
                    account,
                    [{"role": "user", "content": args.chat}],
                    model,
                    False,
                    {},
                    token,
                )
                message = result["choices"][0]["message"]
                print("回答：", message.get("content"))
                if message.get("reasoning_content"):
                    print("思考：", message["reasoning_content"][:500])
                print("usage：", result.get("usage"))
    finally:
        session.close()


if __name__ == "__main__":
    asyncio.run(main())
