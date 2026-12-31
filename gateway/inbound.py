"""Inbound normalization: rate limiting, dedupe, conversation records, and
hand-off to gateway-back (docs/13 §5.1).

The front is the only module that interprets channel payloads; binding state,
the disabled gate and the quota live in gateway-back now, so every accepted
message becomes one ``inbound.message`` event on the front -> back outbox.
"""

import logging

from common import clock
from common.ids import new_id
from common.models import InboundMessage

from gateway import conversations, db
from gateway.back_client import route_key_of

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
        message_id = new_id("m")
        inserted = await db.run(
            self.conn,
            "INSERT OR IGNORE INTO inbound_dedupe(channel,channel_message_id,message_id,created_at) VALUES(?,?,?,?)",
            ib.channel, ib.channel_message_id, message_id, clock.now())
        if not inserted:
            return  # duplicate delivery from the channel

        conversation_id = await conversations.upsert(
            self.conn, ib.channel, ib.channel_user_id,
            ib.conversation_ref, ib.scope, dict(ib.metadata or {}))

        # Tenant is an adapter-level static config (docs/14 T1): the channel app
        # that produced this message decides the tenant, never the message itself.
        adapter = self.hub.adapters.get(ib.channel)
        tenant_id = getattr(adapter, "tenant_id", "default") if adapter else "default"

        event = InboundMessage(
            channel=ib.channel,
            channel_user_id=ib.channel_user_id,
            conversation_id=conversation_id,
            conversation_ref={"ref": ib.conversation_ref} if ib.conversation_ref else {},
            text=ib.text,
            message_id=message_id,
            idempotency_key=message_id,
            tenant_id=tenant_id,
            metadata=dict(ib.metadata or {}),
        )
        await self.hub.back_outbox.enqueue(route_key_of(ib.channel, ib.channel_user_id),
                                           "inbound.message", event)

    async def _too_fast(self, ib) -> None:
        adapter = self.hub.adapters.get(ib.channel)
        if adapter is None:
            return
        from common.models import TextMessage
        from gateway.adapters.base import ChannelTarget
        await adapter.send(
            ChannelTarget(channel_user_id=ib.channel_user_id, conversation_ref=ib.conversation_ref),
            TextMessage(type="text", text="发送过于频繁，请稍后再试。"))