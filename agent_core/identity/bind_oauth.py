import html
import secrets
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from agent_core.errors import OAuthRejected, Unavailable

router = APIRouter()

COOKIE = "bind_nonce"


def page(title: str, message: str, status: int = 200) -> HTMLResponse:
    body = (f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
            f"<body style='font-family:sans-serif;max-width:32em;margin:4em auto'>"
            f"<h2>{html.escape(title)}</h2><p>{html.escape(message)}</p></body>")
    return HTMLResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def _redirect_to_internal(core, raw_state: str, nonce: str) -> RedirectResponse:
    q = urlencode({"client_id": core.s.oauth_client_id, "redirect_uri": core.s.oauth_redirect_uri,
                   "state": raw_state, "scope": core.s.oauth_scopes, "response_type": "code"})
    resp = RedirectResponse(f"{core.s.internal_public_url}/oauth/authorize?{q}", status_code=302)
    resp.set_cookie(COOKIE, nonce, httponly=True, samesite="lax", path="/oauth", max_age=core.s.bind_session_ttl,
                    secure=core.s.core_public_url.startswith("https://"))
    return resp


@router.get("/oauth/bind")
async def bind(request: Request, state: str = ""):
    core = request.app.state.core
    if not state or len(state) > 256:
        return page("绑定失败", "链接无效。请回到聊天里重新发起绑定。", 400)
    raw = await core.identity.create_bind_session("bind", bind_state=state)
    nonce = secrets.token_urlsafe(24)
    await core.identity.attach_nonce(raw, nonce)
    return _redirect_to_internal(core, raw, nonce)


@router.get("/oauth/reauth")
async def reauth(request: Request, ticket: str = ""):
    core = request.app.state.core
    row = await core.identity.get_bind_session(ticket) if ticket else None
    nonce = secrets.token_urlsafe(24)
    if not row or row["kind"] != "reauth" or not await core.identity.attach_nonce(ticket, nonce):
        return page("链接无效", "该重新授权链接无效、已使用或已过期。请回到聊天里获取新的链接。", 400)
    return _redirect_to_internal(core, ticket, nonce)


@router.get("/oauth/callback")
async def callback(request: Request, code: str = "", state: str = "", error: str = ""):
    core = request.app.state.core
    nonce = request.cookies.get(COOKIE, "")
    if error:
        return page("授权未完成", "你取消了授权或授权失败。", 400)
    row = await core.identity.consume_bind_session(state, nonce) if state and nonce else None
    if not row:
        await core.audit.write(None, "oauth", "security.callback_rejected")
        return page("授权失败", "链接无效、已过期，或与发起授权的浏览器不一致。请重新发起。", 400)
    if not code:
        return page("授权失败", "缺少授权码。", 400)

    try:
        token = await core.oauth.exchange_code(code)
        me = await core.internal.me_with_token(token["access_token"])
    except OAuthRejected:
        return page("授权失败", "授权码无效或已过期，请重新发起。", 400)
    except Exception:
        return page("授权失败", "内部系统暂时不可用，请稍后重试。", 502)

    async def reject(reason: str, message: str):
        try:
            await core.oauth.revoke(token["refresh_token"])
        except Exception:
            pass
        await core.audit.write(row["agent_user_id"], "oauth", f"bind.failed", None, {"reason": reason})
        return page("授权失败", message, 400)

    if me.get("status") != "active":
        return await reject("account_inactive", "该内部账号不存在或已停用。")

    if row["kind"] == "reauth":
        uid = row["agent_user_id"]
        if await core.identity.external_uid(uid) != me["uid"]:
            return await reject("uid_mismatch", "登录的账号与原绑定账号不一致。")
        if await core.identity.status(uid) != "active":
            return await reject("agent_user_disabled", "账号不可用。")
        await core.vault.store(uid, token)
        await core.audit.write(uid, "oauth", "identity.reauthed")
        return page("授权成功", "已重新授权，可以回到聊天继续使用。")

    return await _finish_bind(core, row, token, me)


async def _finish_bind(core, row, token: dict, me: dict):
    uid, created = await core.identity.ensure(me["uid"], me.get("name", ""))
    if await core.identity.status(uid) != "active":
        await core.oauth.revoke(token["refresh_token"])
        return page("授权失败", "账号不可用。", 400)
    hold = created or await core.vault.status(uid) != "active"  # a working token for a reused user is not overwritten early
    if hold:
        await core.vault.store(uid, token, status="pending_bind")
    payload = {"state": row["bind_state"], "agent_user_id": uid,
               "display": {"name": me.get("name", ""), "department": me.get("department")}}
    try:
        status, body = await core.connection.confirm_binding(payload)
    except Unavailable:
        await core.audit.write(uid, "oauth", "bind.unconfirmed")
        return page("结果未确认", "绑定结果暂未确认。请在聊天里发一条消息；若无响应，请重新发起绑定。", 202)

    if status == 200:
        if hold:
            await core.vault.activate(uid)
        else:
            await core.vault.store(uid, token)
        await core.audit.write(uid, "oauth", "bind.succeeded")
        return page("绑定成功", f"已绑定到 {me.get('name', '')}，可以回到聊天使用了。")

    if status >= 500 or status == 429:
        await core.audit.write(uid, "oauth", "bind.unconfirmed")
        return page("结果未确认", "绑定结果暂未确认。请在聊天里发一条消息；若无响应，请重新发起绑定。", 202)

    try:
        await core.oauth.revoke(token["refresh_token"])
    except Exception:
        pass
    if hold:
        await core.vault.delete(uid)
    if created:
        await core.identity.delete_new(uid)
    await core.audit.write(uid if not created else None, "oauth", "bind.failed", None, {"http": status})
    msgs = {404: "绑定请求不存在。", 410: "绑定请求已过期或已使用，请回到聊天重新发起。",
            409: "该聊天身份已绑定其他账号。"}
    return page("绑定失败", msgs.get(status, "绑定失败。"), 400)
