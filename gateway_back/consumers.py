"""Agent event consumption (docs/13 §5.3).

back renders terminal/auth events into user-facing messages. The reply context
travels round-trip: the agent echoes back the context it received, so replies
land in the conversation the message came from.
"""

import logging

from gateway_back import db
from common.models import TextMessage

log = logging.getLogger("gateway_back")


async def on_agent_event(hub, row, data: dict) -> None:
    uid = row["agent_user_id"]
    t = row["type"]

    usage = data.get("usage")
    if isinstance(usage, dict):  # terminal events carry usage; quota counts tokens (docs/05 §12.4)
        await hub.usage.record(row["event_id"], uid, row["session_id"] or "", row["run_id"] or "", usage)

    if t == "message.completed":
        # card dedupe (docs/13 §7): a run that issued a confirm card suppresses its
        # trailing text — the card is the user-facing outcome.
        if row["run_id"]:
            hit = await db.fetchone(hub.conn, "SELECT 1 x FROM run_cards WHERE run_id=?", (row["run_id"],))
            if hit:
                log.info("message.completed dropped: run %s issued a card", row["run_id"])
                return
        message = data.get("message") or {"type": "text", "text": ""}
        context = data.get("context")
        if message.get("text") or message.get("type") != "text":
            await hub.outbox.send(uid, message, context, mode="reply" if context else "push")

    elif t == "run.authorization_lost":
        pd = data.get("panel_data") or {}
        url = pd.get("reauth_url")
        system = pd.get("system") or "内部系统"
        if url:
            if await _should_notify(hub, uid, "reauth"):
                await hub.reply(uid, f"内部系统授权已失效，请点击链接重新授权：{url}", data.get("context"))
        else:
            log.warning("authorization_lost without reauth_url: user=%s system=%s", uid, system)

    elif t == "run.authorization_required":
        pd = data.get("panel_data") or {}
        url = pd.get("bind_url")
        display = pd.get("display") or pd.get("system") or "内部系统"
        if url:
            if await _should_notify(hub, uid, f"bind_required_{pd.get('system') or 'default'}"):
                await hub.reply(uid, f"使用 {display} 还需要一次授权，请点击链接完成：{url}",
                                data.get("context"))
        else:
            log.warning("authorization_required without bind_url: user=%s", uid)

    elif t == "run.failed":
        error = data.get("error") or {}
        context = data.get("context")
        if error.get("code") == "authorization_lost":
            # the lost-authorization hint is rendered from run.authorization_lost when
            # present; run.failed only carries the terminal record.
            return
        text = error.get("message") or "处理失败，请稍后重试。"
        await hub.outbox.send(uid, TextMessage(type="text", text=text).model_dump(mode="json"),
                              context, mode="reply" if context else "push")
    # run.cancelled: no user-facing rendering in v1 (docs/05 §5.5)


async def _should_notify(hub, agent_user_id: str, kind: str) -> bool:
    from gateway_back.inbound import should_notify
    return await should_notify(hub, agent_user_id, kind)