"""Agent event consumption: render events into user-facing messages (docs/08 §4.3).

Idempotent via inbox (source="agent", event_id dedupe). v1 renders only
message.completed / run.failed / run.authorization_lost; the rest are
bookkeeping (run.heartbeat feeds the reconciliation patrol, docs/05 §5.5).
"""

import logging

from control_plane import db

log = logging.getLogger("control_plane")


async def _reauth_system(hub, uid: str, data: dict) -> str:
    """Resolve which system needs reauth: event payload first, then revoked vault rows."""
    system = data.get("system")
    if not system:
        rows = await db.fetchall(
            hub.conn, "SELECT system FROM vault_tokens WHERE agent_user_id=? AND status='revoked'", (uid,))
        system = rows[0]["system"] if rows else hub.s.default_bind_system
    return system


async def on_agent_event(hub, row, data: dict) -> None:
    uid = row["agent_user_id"]
    t = row["type"]
    usage = data.get("usage")
    if isinstance(usage, dict) and usage:
        # terminal events carry per-run usage (docs/05 §12.4); attribution comes
        # from the event envelope (persisted on the inbox row), not re-derived
        await hub.usage.record(row["event_id"], uid, row["session_id"] or "", row["run_id"] or "", usage)
    if t == "message.completed":
        # A confirm card issued during this run is the deliverable; the trailing
        # text would only recite it (pre-split behavior, agent_core/run/queue.py).
        if row["run_id"] and await hub.pending.card_issued_in_run(row["run_id"]):
            return
        message = data.get("message") or {"type": "text", "text": ""}
        context = data.get("context")
        if message.get("text") or message.get("type") != "text":
            await hub.outbox.send(uid, message, context, mode="reply" if context else "push")
    elif t == "run.authorization_lost":
        # dedicated event (docs/07 §4.1): the user must re-authorize; notify_reauth
        # is throttled, so replays and duplicate deliveries are safe.
        await hub.notify_reauth(uid, await _reauth_system(hub, uid, data))
    elif t == "run.authorization_required":
        # on-demand additional-system bind (docs/10 §7): agent_core relays the
        # panel's gate payload verbatim; notify_bind is throttled per system,
        # so replays and duplicate deliveries are safe.
        system = (data.get("panel_data") or {}).get("system")
        if system:
            await hub.notify_bind(uid, system)
    elif t == "run.failed":
        error = data.get("error") or {}
        context = data.get("context")
        if error.get("code") == "authorization_lost":
            # defensive: older emitters may still send run.failed for auth loss
            await hub.notify_reauth(uid, await _reauth_system(hub, uid, data))
        else:
            text = error.get("message") or "处理失败，请稍后再试。"
            await hub.outbox.send(uid, {"type": "text", "text": text}, context,
                                  mode="reply" if context else "push")
    # run.queued / run.started / run.heartbeat / run.succeeded / run.cancelled /
    # run.interrupted: no user-facing action in v1 (docs/08 §4.3).