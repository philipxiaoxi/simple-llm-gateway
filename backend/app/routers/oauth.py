from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import get_current_admin
from app.models import Admin, UpstreamAccount
from app.providers import get_provider
from app.schemas import OauthCallbackComplete
from app.services.permission_guard import require_admin_permission
from app.services import gemini_oauth
from app.services.grok_oauth import build_authorize_url, complete_oauth_from_paste, exchange_code, is_loopback_redirect

router = APIRouter(tags=["oauth"])


def oauth_flow(provider_id: str) -> str:
    return "google" if provider_id == "antigravity" else "xai"


@router.get(
    "/api/admin/accounts/{account_id}/oauth/start",
    dependencies=[Depends(require_admin_permission)],
)
def oauth_start(
    account_id: int,
    db: Session = Depends(get_db),
    _: Admin = Depends(get_current_admin),
) -> dict:
    account = db.get(UpstreamAccount, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    provider = get_provider(account.provider)
    if provider.auth_type != "oauth":
        raise HTTPException(status_code=400, detail="该供应商不需要 OAuth")
    flow = oauth_flow(provider.id)
    if flow == "google":
        try:
            authorize_url = gemini_oauth.build_authorize_url(db, account)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {
            "authorize_url": authorize_url,
            # Google 的回调指向用户本机 loopback，网关收不到，只能粘贴
            "needs_paste": True,
            "flow": flow,
            "provider": provider.id,
            "provider_label": provider.label,
        }
    settings = get_settings()
    return {
        "authorize_url": build_authorize_url(db, account),
        "needs_paste": is_loopback_redirect(settings.xai_oauth_redirect_uri),
        "flow": flow,
        "provider": provider.id,
        "provider_label": provider.label,
    }


@router.post("/api/admin/oauth/callback")
async def oauth_callback_complete(
    payload: OauthCallbackComplete,
    db: Session = Depends(get_db),
    _: Admin = Depends(get_current_admin),
) -> dict[str, bool]:
    if payload.account_id is None:
        raise HTTPException(status_code=422, detail="缺少账号")
    account = db.get(UpstreamAccount, payload.account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    try:
        if oauth_flow(account.provider) == "google":
            await gemini_oauth.complete_oauth_from_paste(
                db,
                account_id=account.id,
                pasted=payload.callback_url or "",
                code=payload.code,
                state=payload.state,
            )
        else:
            await complete_oauth_from_paste(
                db,
                account_id=payload.account_id,
                pasted=payload.callback_url or "",
                code=payload.code,
                state=payload.state,
            )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"ok": True}


@router.post("/api/admin/oauth/grok/callback")
async def oauth_grok_callback_complete(
    payload: OauthCallbackComplete,
    db: Session = Depends(get_db),
    _: Admin = Depends(get_current_admin),
) -> dict[str, bool]:
    """兼容旧前端：固定走 xAI 分支。"""
    try:
        await complete_oauth_from_paste(
            db,
            account_id=payload.account_id,
            pasted=payload.callback_url or "",
            code=payload.code,
            state=payload.state,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"ok": True}


@router.get("/api/admin/oauth/grok/callback")
async def oauth_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    frontend = get_settings().app_base_url.rstrip("/")
    if error:
        return RedirectResponse(f"{frontend}/accounts?oauth=error&reason={error}")
    if not code or not state:
        return RedirectResponse(f"{frontend}/accounts?oauth=error&reason=missing")
    try:
        await exchange_code(db, code, state)
    except ValueError:
        return RedirectResponse(f"{frontend}/accounts?oauth=error&reason=exchange")
    return RedirectResponse(f"{frontend}/accounts?oauth=ok")
