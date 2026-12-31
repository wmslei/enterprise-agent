import html
import logging
import secrets
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from control_plane.errors import OAuthRejected, Unavailable

router = APIRouter()
log = logging.getLogger("control_plane.bind")

COOKIE = "bind_nonce"


def page(title: str, message: str, status: int = 200) -> HTMLResponse:
    body = (f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
            f"<body style='font-family:sans-serif;max-width:32em;margin:4em auto'>"
            f"<h2>{html.escape(title)}</h2><p>{html.escape(message)}</p></body>")
    return HTMLResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def _redirect_to_system(hub, system: str, raw_ticket: str, nonce: str) -> RedirectResponse:
    cfg = hub.s.systems[system]
    q = urlencode({"client_id": cfg.client_id, "redirect_uri": hub.s.oauth_redirect_uri,
                   "state": raw_ticket, "scope": cfg.scopes, "response_type": "code"})
    resp = RedirectResponse(f"{cfg.public_url}/oauth/authorize?{q}", status_code=302)
    resp.set_cookie(COOKIE, nonce, httponly=True, samesite="lax", path="/oauth", max_age=hub.s.ticket_ttl,
                    secure=hub.s.hub_public_url.startswith("https://"))
    return resp


@router.get("/oauth/bind")
async def bind(request: Request, state: str = "", ticket: str = "", system: str = ""):
    """Two entry points (docs/10 §6.1):
    - ?state=...       gateway-initiated first bind (system optional, default DEFAULT_BIND_SYSTEM)
    - ?ticket=...&system=...  hub-initiated additional-system bind (ticket carries the system)
    """
    hub = request.app.state.hub
    if bool(state) == bool(ticket):
        return page("绑定失败", "链接无效。请回到聊天里重新发起绑定。", 400)
    nonce = secrets.token_urlsafe(24)
    if ticket:
        if system:
            return page("绑定失败", "链接无效。", 400)
        row = await hub.identity.get_ticket(ticket)
        if not row or row["kind"] != "bind" or not await hub.identity.attach_nonce(ticket, nonce):
            return page("链接无效", "该绑定链接无效、已使用或已过期。请回到聊天里重新发起。", 400)
        return _redirect_to_system(hub, row["system"], ticket, nonce)
    if not state or len(state) > 256:
        return page("绑定失败", "链接无效。请回到聊天里重新发起绑定。", 400)
    system = system or hub.s.default_bind_system
    if system not in hub.s.systems:
        return page("绑定失败", "链接无效。请回到聊天里重新发起绑定。", 400)
    raw = await hub.identity.create_ticket("bind", system, bind_state=state)
    await hub.identity.attach_nonce(raw, nonce)
    return _redirect_to_system(hub, system, raw, nonce)


@router.get("/oauth/reauth")
async def reauth(request: Request, ticket: str = ""):
    hub = request.app.state.hub
    row = await hub.identity.get_ticket(ticket) if ticket else None
    nonce = secrets.token_urlsafe(24)
    if not row or row["kind"] != "reauth" or not await hub.identity.attach_nonce(ticket, nonce):
        return page("链接无效", "该重新授权链接无效、已使用或已过期。请回到聊天里获取新的链接。", 400)
    return _redirect_to_system(hub, row["system"], ticket, nonce)


@router.get("/oauth/callback")
async def callback(request: Request, code: str = "", state: str = "", error: str = ""):
    hub = request.app.state.hub
    nonce = request.cookies.get(COOKIE, "")
    if error:
        return page("授权未完成", "你取消了授权或授权失败。", 400)
    row = await hub.identity.consume_ticket(state, nonce) if state and nonce else None
    if not row:
        await hub.audit.write(None, "oauth", "security.callback_rejected")
        return page("授权失败", "链接无效、已过期，或与发起授权的浏览器不一致。请重新发起。", 400)
    if not code:
        return page("授权失败", "缺少授权码。", 400)

    system = row["system"]
    oauth = hub.oauth[system]
    try:
        token = await oauth.exchange_code(code)
        me = await hub.systems.me_with_token(token["access_token"], system)
    except OAuthRejected:
        return page("授权失败", "授权码无效或已过期，请重新发起。", 400)
    except Exception:
        return page("授权失败", "内部系统暂时不可用，请稍后重试。", 502)

    async def reject(reason: str, message: str):
        try:
            await oauth.revoke(token["refresh_token"])
        except Exception:
            pass
        await hub.audit.write(row["agent_user_id"], "oauth", "bind.failed", None,
                              {"reason": reason, "system": system})
        # the flow ended without a bind: clear the throttle so the next trigger
        # re-sends a fresh link instead of staying silent for notice_interval
        kind = "reauth" if row["kind"] == "reauth" else f"bind_required_{system}"
        try:
            await hub.back.clear_notice(row["agent_user_id"], kind)
        except Exception:
            log.warning("clear_notice failed for %s/%s", row["agent_user_id"], kind)
        return page("授权失败", message, 400)

    if me.get("status") != "active":
        return await reject("account_inactive", "该内部账号不存在或已停用。")

    if row["kind"] == "reauth":
        uid = row["agent_user_id"]
        if await hub.identity.external_uid(uid, system) != me["uid"]:
            return await reject("uid_mismatch", "登录的账号与原绑定账号不一致。")
        _, body = await hub.back.identity_status(uid)
        if body.get("status") != "active":
            return await reject("agent_user_disabled", "账号不可用。")
        await hub.vault.store(uid, system, token, tenant_id=row["tenant_id"])
        await hub.audit.write(uid, "oauth", "identity.reauthed", None, {"system": system})
        return page("授权成功", "已重新授权，可以回到聊天继续使用。")

    return await _finish_bind(hub, row, token, me, system)


async def _finish_bind(hub, row, token: dict, me: dict, system: str):
    """First bind (docs/13 §6): back owns the agent_user lifecycle.

    - (system, uid) already mapped here => confirm back's state for that user (case b)
    - otherwise => ensure: back finds/creates the agent_user by emp_no and returns
      its id (case a); the panel then attaches its local mapping row.
    """
    if row["agent_user_id"]:
        return await _attach_bind(hub, row, token, me, system)

    display = {"name": me.get("name", ""), "department": me.get("department")}
    holder = await hub.identity.by_external_uid(system, me["uid"])
    payload = {"state": row["bind_state"], "system": system, "display": display}
    if holder:
        payload["agent_user_id"] = holder
    else:
        payload["emp_no"] = me.get("emp_no") or ""
    try:
        status, body = (await hub.back.confirm_binding(payload)) if holder \
            else (await hub.back.ensure_binding(payload))
    except Unavailable:
        await hub.audit.write(holder, "oauth", "bind.unconfirmed", None, {"system": system})
        return page("结果未确认", "绑定结果暂未确认。请在聊天里发一条消息；若无响应，请重新发起绑定。", 202)

    if status == 200:
        uid = body.get("agent_user_id") or holder
        if not holder:
            await hub.identity.attach(system, uid, me["uid"],
                                      display_name=body.get("display_name") or display["name"],
                                      tenant_id=row["tenant_id"])
        await hub.vault.store(uid, system, token, tenant_id=row["tenant_id"])
        await hub.audit.write(uid, "oauth", "bind.succeeded", None, {"system": system})
        return page("绑定成功", f"已绑定到 {me.get('name', '')}，可以回到聊天使用了。")

    if status >= 500 or status == 429:
        await hub.audit.write(holder, "oauth", "bind.unconfirmed", None, {"system": system})
        return page("结果未确认", "绑定结果暂未确认。请在聊天里发一条消息；若无响应，请重新发起绑定。", 202)

    try:
        await hub.oauth[system].revoke(token["refresh_token"])
    except Exception:
        pass
    await hub.audit.write(holder, "oauth", "bind.failed", None, {"http": status, "system": system})
    msgs = {404: "绑定请求不存在。", 410: "绑定请求已过期或已使用，请回到聊天重新发起。",
            409: "该聊天身份已绑定其他账号。"}
    return page("绑定失败", msgs.get(status, "绑定失败。"), 400)


async def _attach_bind(hub, row, token: dict, me: dict, system: str):
    """Additional-system bind for an existing agent_user (docs/10 §5.1):
    account-conflict check, then mapping + vault. No new agent_user; the emp_no
    merge lives in back's ensure (docs/13 §6), so nothing to verify here — this
    flow is panel-initiated for a uid the panel already knows."""
    uid = row["agent_user_id"]
    oauth = hub.oauth[system]

    async def reject(reason: str, message: str):
        try:
            await oauth.revoke(token["refresh_token"])
        except Exception:
            pass
        await hub.audit.write(uid, "oauth", "bind.failed", None, {"reason": reason, "system": system})
        try:
            await hub.back.clear_notice(uid, f"bind_required_{system}")
        except Exception:
            log.warning("clear_notice failed for %s/%s", uid, system)
        return page("授权失败", message, 400)

    _, body = await hub.back.identity_status(uid)
    if body.get("status") != "active":
        return await reject("agent_user_disabled", "账号不可用。")

    # account conflict: this account must not already belong to another agent_user
    holder = await hub.identity.by_external_uid(system, me["uid"])
    if holder and holder != uid:
        return await reject("account_conflict", "该账号已绑定到其他用户。")

    # attach mapping + store token
    if holder != uid:
        await hub.identity.attach(system, uid, me["uid"], display_name=me.get("name", ""),
                                  tenant_id=row["tenant_id"])
    await hub.vault.store(uid, system, token, tenant_id=row["tenant_id"])
    await hub.audit.write(uid, "oauth", "bind.succeeded", None, {"system": system, "additional": True})
    return page("绑定成功", f"已绑定 {hub.s.systems[system].display_name} 账号 "
                            f"{me.get('name', '')}，可以回到聊天继续使用了。")
