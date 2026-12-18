"""Handlers for connection-originated and user lifecycle events (docs/03 §4.3, §5.4)."""

import asyncio

from agent_core import cards, db
from agent_core.handlers import approvals as wf
from common import clock


async def dispatch(core, row, data: dict) -> None:
    uid = row["agent_user_id"]
    t = row["type"]
    if t == "message.received":
        await on_message(core, uid, data)
    elif t == "action.invoked":
        await wf.on_action(core, uid, data)
    elif t == "approval.created":
        await wf.on_created(core, uid, data)
    elif t == "approval.changed":
        await wf.on_changed(core, uid, data)
    elif t == "user.disabled":
        await on_disabled(core, uid)
    elif t == "user.enabled":
        await on_enabled(core, uid)
    elif t == "binding.removed":
        core.audit.write(uid, "connection", "binding.removed", data.get("channel"),
                         {"reason": data.get("reason"), "remaining": data.get("remaining_bindings")})


async def on_message(core, uid: str, data: dict) -> None:
    c = data["context"]
    context = {"conversation_id": c["conversation_id"], "reply_to": data["message_id"],
               "channel_metadata": c.get("channel_metadata", {})}
    status = core.identity.status(uid)
    if status != "active":
        if core.identity.should_notify(uid, "disabled"):
            core.reply(uid, "账号不可用，请联系管理员。", context)
        return
    core.vault.activate(uid)  # first message proves the connection module stored mapping A
    text = data["content"].strip()
    if not text:
        return
    if text == "/stop":
        core.runs.cancel_user(uid)
        core.reply(uid, "已停止", context)
        return
    core.runs.submit(uid, text, context)


async def on_disabled(core, uid: str) -> None:
    ident = core.identity
    if ident.status(uid) == "disabled":
        return
    with db.tx(core.conn):
        core.conn.execute("UPDATE agent_users SET status='disabled', disabled_at=? WHERE agent_user_id=?",
                          (clock.now(), uid))
        core.audit.write(uid, "core", "agent_user.disabled")
    core.runs.cancel_user(uid)
    for p in core.pending.active_for_user(uid):
        if core.pending.finish(p["token_hash"], "superseded", {"reason": "user_disabled"}):
            if p["card_msg_id"]:
                core.outbox.update(uid, p["card_msg_id"], cards.result("cancelled", "账号已停用，此确认已失效"))
    core.inbox.ignore_pending(uid, ("message.", "action.", "approval."))
    await core.vault.revoke(uid, reason="user_disabled")


async def on_enabled(core, uid: str) -> None:
    if core.identity.status(uid) != "disabled":
        return
    with db.tx(core.conn):
        core.conn.execute("UPDATE agent_users SET status='active', disabled_at=NULL WHERE agent_user_id=?", (uid,))
        core.audit.write(uid, "core", "agent_user.enabled")
    await core.notify_reauth(uid, force=True)
