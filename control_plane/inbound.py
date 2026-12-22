"""Inbound routing: gateway events -> fast-path checks -> agent command plane (docs/08 §4.2).

Stateless: no queueing here; the agent owns its own queue.
"""

import asyncio
import logging

from control_plane import db
from control_plane.errors import Unavailable
from common.models import AgentMessageIn

log = logging.getLogger("control_plane")


async def on_message(hub, row, data: dict) -> None:
    uid = row["agent_user_id"]
    c = data["context"]
    context = {"conversation_id": c["conversation_id"], "reply_to": data["message_id"],
               "channel_metadata": c.get("channel_metadata", {})}

    if await hub.identity.status(uid) != "active":
        if await hub.identity.should_notify(uid, "disabled"):
            await hub.reply(uid, "账号不可用，请联系管理员。", context)
        return

    # first message proves the gateway module stored mapping A: promote any pending
    # tokens; chat needs at least one usable system (docs/10 §7: per-system tools
    # bind on demand, so other systems may legitimately be unbound).
    rows = await db.fetchall(hub.conn, "SELECT system FROM identity_map_b WHERE agent_user_id=?", (uid,))
    any_active = False
    for r in rows:
        await hub.vault.activate(uid, r["system"])
        if await hub.vault.status(uid, r["system"]) == "active":
            any_active = True
    if not any_active:
        system = rows[0]["system"] if rows else hub.s.default_bind_system
        await hub.notify_reauth(uid, system)
        return

    text = data["content"].strip()
    if not text:
        return

    if await hub.usage.exceeded(uid):  # quota fast path (docs/05 §5.4/§12.4): no run is started
        if await hub.identity.should_notify(uid, "quota"):
            await hub.reply(uid, "今日用量已达上限，请明天再试。", context)
        return

    session_id = await hub.sessions.ensure(uid)
    message = AgentMessageIn(source="user", text=text, context=context, idempotency_key=row["event_id"])
    for attempt in range(3):
        try:
            status, body = await hub.agent.post_message(session_id, message)
        except Unavailable:
            status, body = 503, {}
        if status == 202:
            return
        if status == 429:  # agent queue full
            await hub.reply(uid, "系统繁忙，请稍后再试。", context)
            return
        if status == 503 and attempt < 2:
            await asyncio.sleep(0.5 * (attempt + 1))
            continue
        await hub.audit.write(uid, "hub", "inbound.agent_unreachable", session_id, {"status": status})
        await hub.reply(uid, "服务暂时不可用，请稍后再试。", context)
        return