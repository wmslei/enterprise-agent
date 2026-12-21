"""ConnectionHub: owns the adapter registry and the service objects, and is
the single entry point for channel callbacks (docs/02 §2.2)."""

from common import clock
from common.errors import ApiError
from common.models import TextMessage

from connection import bindings, conversations, db
from connection.adapters.base import ChannelInbound, ChannelTarget
from connection.binding_flow import BindingFlow
from connection.hub_client import HubOutbox
from connection.inbound import Inbound
from connection.router import Router


class ConnectionHub:
    def __init__(self, settings, conn):
        self.s = settings
        self.conn = conn
        self.adapters: dict[str, object] = {}
        self.bindings = bindings
        self.conversations = conversations
        self.binding_flow = BindingFlow(settings, conn, self)
        self.hub_outbox = HubOutbox(settings, conn)
        self.hub_outbox.hub = self  # dead-letter fallback needs adapter access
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
        """Button/card click: only forward bound identities to the control plane (docs/02 §8)."""
        binding = await bindings.get_active(self.conn, act.channel, act.channel_user_id)
        if binding is None:
            conv_ref = act.conversation_ref or ""
            await self.binding_flow._reply(act.channel, act.channel_user_id, conv_ref,
                                           "你还没有绑定账号，请先发送任意消息获取绑定链接。")
            return
        conversation_id = None
        if act.conversation_ref:
            conversation = await conversations.get_by_ref(
                self.conn, act.channel, act.channel_user_id, act.conversation_ref)
            if conversation is not None:
                conversation_id = conversation["conversation_id"]
                scope = conversation["scope"]
            else:
                scope = "direct"
        else:
            scope = "direct"
        if conversation_id is None:
            # ActionContext.conversation_id is required by the contract; make sure
            # a conversation route exists for the clicker.
            conversation_id = await conversations.upsert(
                self.conn, act.channel, act.channel_user_id, binding["agent_user_id"],
                act.conversation_ref or f"{act.channel}:{act.channel_user_id}", scope, act.metadata)
        await self.hub_outbox.enqueue(binding["agent_user_id"], "action.invoked", {
            "agent_user_id": binding["agent_user_id"],
            "action_token": act.action_token,
            "action_id": act.action_id,
            "context": {
                "conversation_id": conversation_id,
                "message_ref": act.message_ref,
                "scope": scope,
                "channel_metadata": act.metadata,
            },
        })

    async def on_command(self, channel: str, channel_user_id: str, command: str,
                         conversation_ref: str | None = None) -> None:
        """Slash commands handled by connection itself; everything else is treated
        as ordinary inbound text (docs/02 §5.1)."""
        if command.strip() == "/unbind":
            binding = await bindings.get_active(self.conn, channel, channel_user_id)
            if binding is None:
                await self.binding_flow._reply(channel, channel_user_id, conversation_ref or "",
                                               "当前没有已绑定的账号。")
                return
            await bindings.unbind_one(self.conn, channel, channel_user_id)
            adapter = self.adapters.get(channel)
            if adapter is not None:
                await adapter.send(ChannelTarget(channel_user_id=channel_user_id,
                                                 conversation_ref=conversation_ref),
                                   TextMessage(type="text", text="已解除绑定，再次发送消息可重新绑定。"))
            remaining = await bindings.count_active(self.conn, binding["agent_user_id"])
            await self.hub_outbox.enqueue(binding["agent_user_id"], "binding.removed", {
                "agent_user_id": binding["agent_user_id"],
                "channel": channel,
                "reason": "user_request",
                "remaining_bindings": remaining,
            })
            return

        # Any other slash command: forward to the control plane as a normal message.
        await self.on_inbound(ChannelInbound(
            channel=channel, channel_user_id=channel_user_id,
            channel_message_id=f"cmd:{command}:{clock.now()}",
            conversation_ref=conversation_ref, scope="direct",
            text=command, metadata={},
        ))