"""ChannelAdapter protocol and the value objects shared between adapters and the hub.

Adapters only convert "channel protocol <-> unified messages". They never do
identity mapping, channel selection, or talk to the control plane directly.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from common.models import Message

if TYPE_CHECKING:
    from connection.hub import ConnectionHub


@dataclass
class ChannelTarget:
    """A delivery target as understood by one adapter."""

    channel_user_id: str
    conversation_ref: str | None = None
    metadata: dict = field(default_factory=dict)


@dataclass
class SendResult:
    ok: bool
    channel_message_id: str | None = None
    error: str | None = None


@dataclass
class ChannelInbound:
    channel: str
    channel_user_id: str          # channel-internal user id (the open_id equivalent)
    channel_message_id: str       # channel-internal message id, used for dedupe
    conversation_ref: str         # channel-internal conversation id
    scope: str                    # "direct" | "group"
    text: str
    metadata: dict = field(default_factory=dict)


@dataclass
class ChannelAction:
    """A confirm/cancel click. channel_user_id is the CLICKER, taken from the
    authenticated connection, never from frame content."""

    channel: str
    channel_user_id: str
    action_token: str
    action_id: str
    message_ref: str
    conversation_ref: str
    metadata: dict = field(default_factory=dict)


@dataclass
class ChannelCommand:
    """A command handled by the connection module itself (currently only /unbind)."""

    channel: str
    channel_user_id: str
    command: str
    conversation_ref: str
    metadata: dict = field(default_factory=dict)


@runtime_checkable
class ChannelAdapter(Protocol):
    name: str
    supports_update: bool  # if False, the hub downgrades updates to appended sends

    async def start(self, hub: "ConnectionHub") -> None: ...

    async def send(self, target: ChannelTarget, message: Message, *,
                   message_ref: str | None = None) -> SendResult: ...

    async def update(self, target: ChannelTarget, channel_message_id: str,
                     message: Message) -> SendResult: ...