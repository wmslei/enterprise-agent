"""GatewayHub: owns the adapter registry and the service objects, and is
the single entry point for channel callbacks (docs/02 §2.2).

Since docs/13 the front is a pure normalization entry: no binding state, no
binding flow. Every inbound message and every action click is queued for
gateway-back on the front -> back outbox, keyed by route_key.
"""

from common import clock

from gateway import conversations, db
from gateway.adapters.base import ChannelInbound
from gateway.back_client import BackOutbox, route_key_of
from gateway.inbound import Inbound
from gateway.router import Router


class GatewayHub:
    def __init__(self, settings, conn):
        self.s = settings
        self.conn = conn
        self.adapters: dict[str, object] = {}
        self.conversations = conversations
        self.back_outbox = BackOutbox(settings, conn)
        self.back_outbox.hub = self  # dead-letter fallback needs adapter access
        self.inbound = Inbound(settings, conn, self)
        self.router = Router(settings, conn, self)

    def register(self, adapter) -> None:
        self.adapters[adapter.name] = adapter
        start = getattr(adapter, "on_hub", None)
        if start is not None:
            start(self)

    # --- channel callbacks -----------------------------------------------------------

    async def on_inbound(self, ib: ChannelInbound) -> None:
        await self.inbound.handle(ib)

    async def on_action(self, act) -> None:
        """Button/card click: normalize and forward to gateway-back (docs/13 §5.1).

        Binding resolution and the agent_user_id lookup happen in gateway-back;
        the front only guarantees a conversation route exists for the clicker so
        the panel's reply can find its way home.
        """
        conversation = None
        if act.conversation_ref:
            conversation = await conversations.get_by_ref(
                self.conn, act.channel, act.channel_user_id, act.conversation_ref)
        if conversation is None:
            conversation_ref = act.conversation_ref or f"{act.channel}:{act.channel_user_id}"
            conversation_id = await conversations.upsert(
                self.conn, act.channel, act.channel_user_id,
                conversation_ref, "direct", dict(act.metadata or {}))
            scope = "direct"
        else:
            conversation_id = conversation["conversation_id"]
            scope = conversation["scope"]
        from common.models import FrontActionInvoked
        event = FrontActionInvoked(
            channel=act.channel,
            channel_user_id=act.channel_user_id,
            conversation_id=conversation_id,
            scope=scope,
            action_token=act.action_token,
            action_id=act.action_id,
            message_ref=act.message_ref or None,
            metadata=dict(act.metadata or {}),
        )
        await self.back_outbox.enqueue(route_key_of(act.channel, act.channel_user_id),
                                       "action.invoked", event)

    async def on_command(self, channel: str, channel_user_id: str, command: str,
                         conversation_ref: str | None = None) -> None:
        """Slash commands are normalized into ordinary inbound messages and
        handled by gateway-back (docs/13 §5.1: /unbind included)."""
        await self.on_inbound(ChannelInbound(
            channel=channel, channel_user_id=channel_user_id,
            channel_message_id=f"cmd:{command}:{clock.now()}",
            conversation_ref=conversation_ref or f"{channel}:{channel_user_id}",
            scope="direct",
            text=command, metadata={},
        ))