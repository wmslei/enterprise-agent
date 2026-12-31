"""User lifecycle events: disable / enable (docs/13 §5.5a).

The panel stays the OA event entry point but no longer owns agent_users,
inbox, sessions or channel bindings: the local part (vault revocation, pending
card retirement, in-flight card invalidation via back's update queue) runs
first, then the state change is pushed to gateway-back, which owns
agent_users.status, in-flight queue cleanup, session deletion and conversation
purge. On re-enable the panel re-prompts per-system reauth for every mapped
identity.
"""

from control_plane import cards, db
from control_plane.errors import Unavailable


async def on_disabled(hub, uid: str) -> None:
    await hub.audit.write(uid, "hub", "agent_user.disabled", None, {"reason": "user_disabled"})
    # local part first: retire confirm cards so users cannot act on them anymore
    for p in await hub.pending.active_for_user(uid):
        if await hub.pending.finish(p["token_hash"], "superseded", {"reason": "user_disabled"}):
            if p["card_msg_id"]:
                await hub.back.update_message(
                    uid, p["card_msg_id"], cards.result("cancelled", "账号已停用，此确认已失效"))
    await hub.vault.revoke_all(uid, reason="user_disabled")  # every system, docs/10 §7
    # then the authoritative state change in gateway-back (idempotent there)
    try:
        status, body = await hub.back.lifecycle_status(
            {"agent_user_id": uid, "status": "disabled", "reason": "user_disabled"})
    except Unavailable as e:
        status, body = 503, {"error": str(e)}
    if status not in (200, 202):
        # back is the source of truth; a failed push must not silently leave
        # the user active.
        raise RuntimeError(f"lifecycle/status push failed for {uid}: http {status} {body}")


async def on_enabled(hub, uid: str) -> None:
    try:
        status, body = await hub.back.lifecycle_status(
            {"agent_user_id": uid, "status": "active", "reason": "user_enabled"})
    except Unavailable as e:
        status, body = 503, {"error": str(e)}
    if status not in (200, 202):
        raise RuntimeError(f"lifecycle/status push failed for {uid}: http {status} {body}")
    await hub.audit.write(uid, "hub", "agent_user.enabled")
    rows = await db.fetchall(hub.conn, "SELECT system FROM identity_map_b WHERE agent_user_id=?", (uid,))
    for r in rows:
        await hub.notify_reauth(uid, r["system"], force=True)