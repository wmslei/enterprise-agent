"""Inbound normalization: dedupe, rate limit, conversation upsert, back enqueue."""

import json

import pytest

from gateway import conversations, db
from gateway.adapters.base import ChannelAction, ChannelInbound

from tests.gateway.conftest import FakeAdapter

pytestmark = pytest.mark.anyio


def _ib(uid="alice", cmid="cm1", text="你好", channel="simple_chat"):
    return ChannelInbound(channel=channel, channel_user_id=uid, channel_message_id=cmid,
                          conversation_ref=f"chat:{uid}", scope="direct", text=text, metadata={})


async def test_inbound_enqueues_inbound_message(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    await hub.on_inbound(_ib())
    rows = await db.fetchall(conn, "SELECT * FROM hub_outbox")
    assert len(rows) == 1
    assert rows[0]["type"] == "inbound.message"
    assert rows[0]["route_key"] == "simple_chat:alice"
    data = json.loads(rows[0]["data_json"])
    assert data["text"] == "你好"
    assert data["conversation_id"].startswith("c_")
    assert data["conversation_ref"] == {"ref": "chat:alice"}
    # the front no longer answers unbound users with a guide; back does that
    assert fake.sent == []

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
    await hub.on_inbound(_ib(cmid="cm_dup"))
    await hub.on_inbound(_ib(cmid="cm_dup"))
    rows = await db.fetchall(conn, "SELECT * FROM hub_outbox")
    assert len(rows) == 1


async def test_rate_limit_drops_and_notices_once(hub, conn, settings):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    # burst=5: the first 5 pass, the 6th is dropped with a notice; further drops are silent
    for i in range(8):
        await hub.on_inbound(_ib(cmid=f"cm{i}"))
    rows = await db.fetchall(conn, "SELECT * FROM hub_outbox")
    assert len(rows) == settings.rate_burst
    notices = [t for t in fake.texts() if "频繁" in t]
    assert len(notices) == 1


async def test_action_enqueues_action_invoked(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    await hub.on_action(ChannelAction(
        channel="simple_chat", channel_user_id="alice", action_token="t", action_id="a",
        message_ref="mr_x", conversation_ref="chat:alice", metadata={}))
    rows = await db.fetchall(conn, "SELECT * FROM hub_outbox")
    assert len(rows) == 1
    assert rows[0]["type"] == "action.invoked"
    assert rows[0]["route_key"] == "simple_chat:alice"
    data = json.loads(rows[0]["data_json"])
    assert data["action_token"] == "t"
    assert data["conversation_id"].startswith("c_")


async def test_command_normalized_to_inbound(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    await hub.on_command("simple_chat", "alice", "/unbind")
    rows = await db.fetchall(conn, "SELECT * FROM hub_outbox")
    assert len(rows) == 1
    assert rows[0]["type"] == "inbound.message"
    assert json.loads(rows[0]["data_json"])["text"] == "/unbind"

async def test_inbound_event_carries_adapter_tenant(hub, conn):
    # the tenant is an adapter-level static config stamped by front (docs/14 T1)
    fake = FakeAdapter("simple_chat")
    fake.tenant_id = "acme"
    hub.register(fake)
    await hub.on_inbound(_ib(cmid="cm_t1"))
    rows = await db.fetchall(conn, "SELECT data_json FROM hub_outbox")
    data = json.loads(rows[0]["data_json"])
    assert data["tenant_id"] == "acme"


async def test_inbound_event_tenant_defaults_without_adapter_attr(hub, conn):
    hub.register(FakeAdapter("simple_chat"))  # no tenant_id attribute
    await hub.on_inbound(_ib(cmid="cm_t2"))
    rows = await db.fetchall(conn, "SELECT data_json FROM hub_outbox")
    data = json.loads(rows[0]["data_json"])
    assert data["tenant_id"] == "default"
