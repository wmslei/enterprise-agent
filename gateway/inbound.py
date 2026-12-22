"""Inbound normalization: rate limiting, dedupe, mapping-A lookup, and the
message.received / binding guidance split (docs/02 §5)."""

import logging

from common import clock
from common.ids import new_id

from gateway import bindings, conversations, db

log = logging.getLogger("gateway")


class RateLimiter:
    """Token bucket per channel identity: `burst` capacity, refilled at `per_min`/60 per second."""

    def __init__(self, per_min: int, burst: int):
        self.per_min = per_min
        self.burst = float(burst)
        self._buckets: dict[tuple, tuple[float, float]] = {}  # key -> (tokens, last_refill)
        self._notices: dict[tuple, float] = {}  # key -> last notice time

    def allow(self, key: tuple) -> bool:
        now = clock.now()
        tokens, last = self._buckets.get(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - last) * self.per_min / 60.0)
        if tokens < 1.0:
            self._buckets[key] = (tokens, now)
            return False
        self._buckets[key] = (tokens - 1.0, now)
        return True

    def notice_allowed(self, key: tuple, window: float = 60.0) -> bool:
        now = clock.now()
        last = self._notices.get(key)
        if last is not None and now - last < window:
            return False
        self._notices[key] = now
        return True


class Inbound:
    def __init__(self, settings, conn, hub):
        self.s = settings
        self.conn = conn
        self.hub = hub
        self.limiter = RateLimiter(settings.rate_per_min, settings.rate_burst)

    async def handle(self, ib) -> None:
        key = (ib.channel, ib.channel_user_id)

        if not self.limiter.allow(key):
            if self.limiter.notice_allowed(key):
                await self._too_fast(ib)
            return

        # Dedupe on (channel, channel_message_id)
        inserted = await db.run(
            self.conn,
            "INSERT OR IGNORE INTO inbound_dedupe(channel,channel_message_id,message_id,created_at) VALUES(?,?,?,?)",
            ib.channel, ib.channel_message_id, new_id("m"), clock.now())
        if not inserted:
            return  # duplicate delivery from the channel

        binding = await bindings.get_active(self.conn, ib.channel, ib.channel_user_id)
        if binding is None:
            await self.hub.binding_flow.guide(ib.channel, ib.channel_user_id, ib.conversation_ref)
            return

        metadata = dict(ib.metadata or {})
        if binding["system"]:  # record-only (docs/10 §6.2)
            metadata.setdefault("bound_system", binding["system"])
        conversation_id = await conversations.upsert(
            self.conn, ib.channel, ib.channel_user_id, binding["agent_user_id"],
            ib.conversation_ref, ib.scope, metadata)
        message_id = (await db.fetchone(
            self.conn, "SELECT message_id FROM inbound_dedupe WHERE channel=? AND channel_message_id=?",
            (ib.channel, ib.channel_message_id)))["message_id"]

        await self.hub.hub_outbox.enqueue(binding["agent_user_id"], "message.received", {
            "agent_user_id": binding["agent_user_id"],
            "message_id": message_id,
            "context": {
                "conversation_id": conversation_id,
                "reply_to": None,
                "scope": ib.scope,
                "channel_metadata": ib.metadata,
            },
            "content": ib.text,
            "attachments": [],
        })

    async def _too_fast(self, ib) -> None:
        adapter = self.hub.adapters.get(ib.channel)
        if adapter is None:
            return
        from common.models import TextMessage
        from gateway.adapters.base import ChannelTarget
        await adapter.send(
            ChannelTarget(channel_user_id=ib.channel_user_id, conversation_ref=ib.conversation_ref),
            TextMessage(type="text", text="发送过于频繁，请稍后再试。"))