"""Agent event consumption: render events into user-facing messages (docs/08 §4.3).

Idempotent via inbox (source="agent", event_id dedupe). v1 renders only
message.completed / run.failed; the rest are bookkeeping for reconciliation (Phase C).
"""

import logging

log = logging.getLogger("control_plane")


async def on_agent_event(hub, row, data: dict) -> None:
    uid = row["agent_user_id"]
    t = row["type"]
    if t == "message.completed":
        message = data.get("message") or {"type": "text", "text": ""}
        context = data.get("context")
        if message.get("text") or message.get("type") != "text":
            await hub.outbox.send(uid, message, context, mode="reply" if context else "push")
    elif t == "run.failed":
        error = data.get("error") or {}
        context = data.get("context")
        if error.get("code") == "authorization_lost":
            await hub.notify_reauth(uid)
        else:
            text = error.get("message") or "处理失败，请稍后再试。"
            await hub.outbox.send(uid, {"type": "text", "text": text}, context,
                                  mode="reply" if context else "push")
    # run.queued / run.started / run.heartbeat / run.succeeded / run.cancelled /
    # run.interrupted: no user-facing action in v1 (docs/08 §4.3).