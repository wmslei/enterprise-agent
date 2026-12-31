"""Outbound: channel selection and delivery for POST /messages and
PUT /messages/{ref} (docs/13 §5.1).

Routing rules (docs/13 review decision): the front no longer resolves
bindings. In reply mode a conversation_id hit routes unconditionally to that
conversation; the resolved `targets` from gateway-back serve as fallback. In
push mode targets are tried in order and the first success wins unless
`must_deliver` is set.
"""

import json
import logging

from common import clock
from common.errors import ApiError
from common.ids import new_id
from common.models import SendMessageResponse

from gateway import conversations, db
from gateway.adapters.base import ChannelTarget

log = logging.getLogger("gateway")


class Router:
    def __init__(self, settings, conn, hub):
        self.s = settings
        self.conn = conn
        self.hub = hub

    # --- send ---------------------------------------------------------------------

    async def send(self, req) -> SendMessageResponse:
        cached = await db.fetchone(self.conn, "SELECT response_json FROM outbound_log WHERE msg_id=?",
                                   (req.msg_id,))
        if cached:
            resp = SendMessageResponse.model_validate_json(cached["response_json"])
            if resp.status == "delivered":
                return resp
            # A failed send delivered nothing on every channel, so re-attempting
            # it cannot duplicate; don't replay the stale failed response
            # (docs/13 §5: back tracks the sync delivered/failed and retries).

        conv = None
        if req.delivery.mode == "reply" and req.context and req.context.conversation_id:
            conv = await conversations.get(self.conn, req.context.conversation_id)

        message_ref = new_id("mr")
        deliveries = []
        for channel, target in self._candidates(req, conv):
            adapter = self.hub.adapters.get(channel)
            if adapter is None:
                deliveries.append({"channel": channel, "status": "failed", "error": "no_adapter"})
                continue
            # Record the delivery *before* pushing: a client may act on the
            # message immediately (e.g. card button) and action verification
            # would race the post-push record otherwise. Removed on failure.
            await self._record_delivery(message_ref, req.to, channel, target.channel_user_id, None)
            result = await adapter.send(target, req.message, message_ref=message_ref)
            if result.ok:
                deliveries.append({"channel": channel, "status": "delivered", "error": None})
                if result.channel_message_id:
                    async with db.tx(self.conn):
                        await db.run(self.conn,
                            "UPDATE message_deliveries SET channel_message_id=? "
                            "WHERE message_ref=? AND channel=? AND channel_user_id=?",
                            result.channel_message_id, message_ref, channel, target.channel_user_id)
                if not req.delivery.must_deliver:
                    break
            else:
                async with db.tx(self.conn):
                    await db.run(self.conn,
                        "DELETE FROM message_deliveries WHERE message_ref=? AND channel=? AND channel_user_id=?",
                        message_ref, channel, target.channel_user_id)
                deliveries.append({"channel": channel, "status": "failed", "error": result.error})

        ok = any(d["status"] == "delivered" for d in deliveries)
        if not ok:
            # No delivery succeeded: drop the refs row so later updates 404
            # instead of silently applying to nothing.
            async with db.tx(self.conn):
                await db.run(self.conn, "DELETE FROM message_refs WHERE message_ref=?", message_ref)
        resp = SendMessageResponse(msg_id=req.msg_id, message_ref=message_ref,
                                   status="delivered" if ok else "failed",
                                   deliveries=deliveries)
        async with db.tx(self.conn):
            # REPLACE (not IGNORE): a successful re-attempt must overwrite a
            # previously cached failed response for the same msg_id.
            await db.run(self.conn, "INSERT OR REPLACE INTO outbound_log(msg_id,response_json,created_at) "
                         "VALUES(?,?,?)", req.msg_id, resp.model_dump_json(), clock.now())
        return resp

    def _candidates(self, req, conv) -> list[tuple[str, ChannelTarget]]:
        """Candidate (channel, target) list: conversation hit first, then targets."""
        target_targets = [
            (t.channel, ChannelTarget(channel_user_id=t.channel_user_id,
                                      conversation_ref=(t.conversation_ref or {}).get("ref"),
                                      metadata=t.metadata or {}))
            for t in req.targets
        ]
        if conv is not None:
            key = (conv["channel"], conv["channel_user_id"])
            target = ChannelTarget(channel_user_id=conv["channel_user_id"],
                                   conversation_ref=conv["conversation_ref"],
                                   metadata=json.loads(conv["metadata_json"] or "{}"))
            rest = [(ch, t) for (ch, t) in target_targets
                    if (ch, t.channel_user_id) != key]
            return [(key[0], target)] + rest
        return target_targets

    async def _record_delivery(self, message_ref: str, agent_user_id: str, channel: str,
                               channel_user_id: str, channel_message_id: str | None) -> None:
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT OR IGNORE INTO message_refs(message_ref,agent_user_id,last_seq,created_at) VALUES(?,?,1,?)",
                message_ref, agent_user_id, clock.now())
            await db.run(
                self.conn,
                "INSERT OR REPLACE INTO message_deliveries(message_ref,channel,channel_user_id,channel_message_id) "
                "VALUES(?,?,?,?)", message_ref, channel, channel_user_id, channel_message_id)

    # --- update ---------------------------------------------------------------------

    async def update(self, message_ref: str, seq: int, message) -> dict:
        row = await db.fetchone(self.conn, "SELECT * FROM message_refs WHERE message_ref=?", (message_ref,))
        if row is None:
            raise ApiError(404, "not_found", "unknown message_ref")
        if seq <= row["last_seq"]:
            return {"applied": False}

        # Advance last_seq atomically before delivering, so a stale concurrent
        # update can never overwrite a newer version.
        async with db.tx(self.conn):
            moved = await db.run(self.conn, "UPDATE message_refs SET last_seq=? WHERE message_ref=? AND last_seq<?",
                                 seq, message_ref, seq)
            if not moved:
                return {"applied": False}

        deliveries = await db.fetchall(self.conn, "SELECT * FROM message_deliveries WHERE message_ref=?",
                                       (message_ref,))
        for d in deliveries:
            adapter = self.hub.adapters.get(d["channel"])
            if adapter is None:
                continue
            target = ChannelTarget(channel_user_id=d["channel_user_id"])
            if adapter.supports_update and d["channel_message_id"]:
                result = await adapter.update(target, d["channel_message_id"], message)
            else:
                result = await adapter.send(target, message)  # downgrade: append a new message
            if not result.ok:
                log.error("update delivery failed: ref=%s seq=%s channel=%s msg_id=%s error=%s",
                          message_ref, seq, d["channel"], d["channel_message_id"], result.error)
        return {"applied": True}