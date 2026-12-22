"""User lifecycle events: disable / enable / unbind (migrated from agent_core/handlers/dispatch.py)."""

from control_plane import cards, db
from common import clock


async def on_disabled(hub, uid: str) -> None:
    if await hub.identity.status(uid) == "disabled":
        return
    async with db.tx(hub.conn):
        await db.run(hub.conn, "UPDATE agent_users SET status='disabled', disabled_at=? WHERE agent_user_id=?",
                     clock.now(), uid)
        await hub.audit.write(uid, "hub", "agent_user.disabled")
    for p in await hub.pending.active_for_user(uid):
        if await hub.pending.finish(p["token_hash"], "superseded", {"reason": "user_disabled"}):
            if p["card_msg_id"]:
                await hub.outbox.update(uid, p["card_msg_id"], cards.result("cancelled", "账号已停用，此确认已失效"))
    await hub.inbox.ignore_pending(uid, ("message.", "action.", "approval."))
    await hub.vault.revoke_all(uid, reason="user_disabled")  # every system, docs/10 §7
    await hub.sessions.delete(uid)  # compliance: history must go with the account (docs/05 §3.1)


async def on_enabled(hub, uid: str) -> None:
    if await hub.identity.status(uid) != "disabled":
        return
    async with db.tx(hub.conn):
        await db.run(hub.conn, "UPDATE agent_users SET status='active', disabled_at=NULL WHERE agent_user_id=?",
                     (uid,))
        await hub.audit.write(uid, "hub", "agent_user.enabled")
    rows = await db.fetchall(hub.conn, "SELECT system FROM identity_map_b WHERE agent_user_id=?", (uid,))
    for r in rows:
        await hub.notify_reauth(uid, r["system"], force=True)


async def on_binding_removed(hub, uid: str, data: dict) -> None:
    await hub.audit.write(uid, "gateway", "binding.removed", data.get("channel"),
                          {"reason": data.get("reason"), "remaining": data.get("remaining_bindings")})
    if not data.get("remaining_bindings"):  # last channel gone: no way to reach the user anymore
        await hub.sessions.delete(uid)