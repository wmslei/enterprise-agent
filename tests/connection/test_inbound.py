"""Inbound handling: dedupe, unbound guide, message.received enqueue, rate limit."""

import pytest

from connection import bindings, conversations, db
from connection.adapters.base import ChannelInbound

from tests.connection.conftest import FakeAdapter

pytestmark = pytest.mark.anyio


def _ib(uid="alice", cmid="cm1", text="你好", channel="simple_chat"):
    return ChannelInbound(channel=channel, channel_user_id=uid, channel_message_id=cmid,
                          conversation_ref=f"chat:{uid}", scope="direct", text=text, metadata={})


async def test_unbound_inbound_sends_guide(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    await hub.on_inbound(_ib())
    assert len(fake.sent) == 1
    assert "绑定" in fake.texts()[0]
    # nothing was enqueued for the control plane
    rows = await db.fetchall(conn, "SELECT * FROM hub_outbox")
    assert rows == []


async def test_bound_inbound_enqueues_message_received(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    await bindings.create(conn, "simple_chat", "alice", "au_1", "Alice")

    await hub.on_inbound(_ib())
    rows = await db.fetchall(conn, "SELECT * FROM hub_outbox")
    assert len(rows) == 1
    import json
    data = json.loads(rows[0]["data_json"])
    assert rows[0]["type"] == "message.received"
    assert data["agent_user_id"] == "au_1"
    assert data["content"] == "你好"
    assert data["context"]["scope"] == "direct"
    assert data["context"]["conversation_id"].startswith("c_")

    # conversation route exists and is stable across messages
    conv = await conversations.get_by_ref(conn, "simple_chat", "alice", "chat:alice")
    assert conv is not None
    await hub.on_inbound(_ib(cmid="cm2"))
    conv2 = await conversations.get_by_ref(conn, "simple_chat", "alice", "chat:alice")
    assert conv2["conversation_id"] == conv["conversation_id"]
    assert len(await db.fetchall(conn, "SELECT * FROM hub_outbox")) == 2


async def test_duplicate_channel_message_id_dropped(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    await bindings.create(conn, "simple_chat", "alice", "au_1")
    await hub.on_inbound(_ib(cmid="cm_dup"))
    await hub.on_inbound(_ib(cmid="cm_dup"))
    rows = await db.fetchall(conn, "SELECT * FROM hub_outbox")
    assert len(rows) == 1


async def test_rate_limit_drops_and_notices_once(hub, conn, settings):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    await bindings.create(conn, "simple_chat", "alice", "au_1")
    # burst=5: the first 5 pass, the 6th is dropped with a notice; further drops are silent
    for i in range(8):
        await hub.on_inbound(_ib(cmid=f"cm{i}"))
    rows = await db.fetchall(conn, "SELECT * FROM hub_outbox")
    assert len(rows) == settings.rate_burst
    notices = [t for t in fake.texts() if "频繁" in t]
    assert len(notices) == 1


async def test_unbound_action_sends_guidance(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    from connection.adapters.base import ChannelAction
    await hub.on_action(ChannelAction(
        channel="simple_chat", channel_user_id="alice", action_token="t", action_id="a",
        message_ref="mr_x", conversation_ref="chat:alice", metadata={}))
    assert len(fake.sent) == 1
    assert "绑定" in fake.texts()[0]