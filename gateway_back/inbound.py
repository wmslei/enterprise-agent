"""Inbound processing: front events -> gate checks -> agent command plane (docs/13 §8).

Gate order per inbound.message: binding lookup (unbound -> guide) -> agent_user
status (disabled -> throttled fixed reply) -> daily quota -> session ensure ->
post_message. The agent owns its own queue; no queueing here.
"""

import asyncio
import logging

from gateway_back import bindings, db
from gateway_back.errors import Unavailable
from common import clock
from common.models import AgentMessageIn

log = logging.getLogger("gateway_back")


async def on_inbound(hub, row, data: dict) -> None:
    channel = data["channel"]
    channel_user_id = data["channel_user_id"]
    text = (data.get("text") or "").strip()
    if not text:
        return

    binding = await bindings.get_active(hub.conn, channel, channel_user_id)
    if binding is None:
        # Defensive: the webhook already guides unbound identities. Re-guide here
        # only if the binding vanished between webhook and consume.
        await hub.binding_flow.guide(channel, channel_user_id, data["conversation_id"],
                                     data.get("tenant_id", "default"))
        return

    uid = binding["agent_user_id"]
    context = {"conversation_id": data["conversation_id"], "reply_to": data["message_id"],
               "channel_metadata": data.get("metadata") or {}}

    # /unbind: a chat command, normalized by front into a plain inbound message.
    if text == "/unbind":
        await bindings.unbind_one(hub.conn, channel, channel_user_id)
        try:
            await hub.front.purge_conversations(channel, channel_user_id)
        except Unavailable:
            log.warning("front conversation purge failed for %s/%s", channel, channel_user_id)
        await hub.reply(uid, "已解除绑定，再次发送消息可重新绑定。", context)
        if not await bindings.count_active(hub.conn, uid):
            await hub.sessions.delete(uid)
        return

    status = await bindings.user_status(hub.conn, uid)
    if status != "active":
        if status == "disabled" and await should_notify(hub, uid, "disabled"):
            await hub.reply(uid, "账号不可用，请联系管理员。", context)
        return

    # docs/14 §5: the agent_users row is the authority on a user's tenant — the
    # event payload is a passthrough that may disagree with it. Resolve once and
    # use it for the quota gate and the run's passthrough, so gate, ledger and
    # run all agree on one tenant.
    tenant_id = await hub.usage.tenant_of(uid)
    if await hub.usage.exceeded(uid, tenant_id):  # quota fast path (docs/13 §8 step 3): no run is started
        if await should_notify(hub, uid, "quota"):
            await hub.reply(uid, "今日用量已达上限，请明天再试。", context)
        return

    session_id = await hub.sessions.ensure(uid)
    message = AgentMessageIn(source="user", text=text, context=context,
                             idempotency_key=data["idempotency_key"], agent_user_id=uid,
                             tenant_id=tenant_id)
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
        log.warning("agent unreachable for %s: http %s", uid, status)
        await hub.reply(uid, "服务暂时不可用，请稍后再试。", context)
        return


async def should_notify(hub, agent_user_id: str, kind: str) -> bool:
    """Rate-limit fixed rejection notices (quota / disabled); True when due."""
    now = clock.now()
    row = await db.fetchone(
        hub.conn, "SELECT last_at FROM notices WHERE agent_user_id=? AND kind=?",
        (agent_user_id, kind))
    if row and now - row["last_at"] < hub.s.notice_interval:
        return False
    await mark_notice(hub, agent_user_id, kind)
    return True


async def mark_notice(hub, agent_user_id: str, kind: str) -> None:
    """Record a notice send (also used by forced /messages notices) so later
    non-forced notices of the same kind are rate-limited."""
    async with db.tx(hub.conn):
        await db.run(
            hub.conn,
            "INSERT INTO notices(agent_user_id,kind,last_at) VALUES(?,?,?) "
            "ON CONFLICT(agent_user_id,kind) DO UPDATE SET last_at=excluded.last_at",
            (agent_user_id, kind, clock.now()))