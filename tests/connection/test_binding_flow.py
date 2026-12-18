"""Binding confirm / unbind operations and the unbound guide flow."""

import re

import pytest

from common.errors import ApiError
from connection import bindings, db
from connection.adapters.base import ChannelInbound

from tests.connection.conftest import FakeAdapter

pytestmark = pytest.mark.anyio


async def _guide_state(hub, fake, uid="alice", channel="simple_chat"):
    """Trigger the unbound guide and return the binding state from the link."""
    await hub.on_inbound(ChannelInbound(
        channel=channel, channel_user_id=uid, channel_message_id="cm1",
        conversation_ref=f"chat:{uid}", scope="direct", text="你好", metadata={}))
    text = fake.texts()[0]
    m = re.search(r"state=([\w-]+)", text)
    assert m, f"no binding link in guide text: {text}"
    return m.group(1)


async def test_guide_link_and_throttle(hub, conn, settings):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    state = await _guide_state(hub, fake)
    assert "oauth/bind" in fake.texts()[0]

    # Second message in the same window: only the throttle notice, no new link.
    await hub.on_inbound(ChannelInbound(
        channel="simple_chat", channel_user_id="alice", channel_message_id="cm2",
        conversation_ref="chat:alice", scope="direct", text="在吗", metadata={}))
    assert len(fake.sent) == 2
    assert "绑定链接已发送" in fake.texts()[1]
    assert len(fake.texts()) == 2


async def test_guide_state_reuse_within_window(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    state1 = await _guide_state(hub, fake)
    # Force the throttle window to allow another link by resetting the counter.
    await db.run(conn, "UPDATE bind_throttle SET link_count=0")
    await hub.on_inbound(ChannelInbound(
        channel="simple_chat", channel_user_id="alice", channel_message_id="cm2",
        conversation_ref="chat:alice", scope="direct", text="在吗", metadata={}))
    state2 = re.search(r"state=([\w-]+)", fake.texts()[1]).group(1)
    assert state1 == state2  # live unused state is reused, not minted fresh


async def test_confirm_creates_binding_and_notifies(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    state = await _guide_state(hub, fake)

    assert await hub.binding_flow.confirm(state, "au_1", "Alice") is True
    row = await bindings.get_active(conn, "simple_chat", "alice")
    assert row is not None and row["agent_user_id"] == "au_1"
    # bound confirmation + notification frames were pushed
    assert any("已绑定" in t for t in fake.texts())
    # state is now used
    used = await db.fetchone(conn, "SELECT used_at FROM binding_states WHERE used_at IS NOT NULL")
    assert used is not None


async def test_confirm_unknown_state_404(hub):
    with pytest.raises(ApiError) as ei:
        await hub.binding_flow.confirm("nope", "au_1", "Alice")
    assert ei.value.status == 404


async def test_confirm_conflict_409(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    state = await _guide_state(hub, fake)
    await hub.binding_flow.confirm(state, "au_1", "Alice")
    # Same identity, different agent user -> conflict
    with pytest.raises(ApiError) as ei:
        await hub.binding_flow.confirm(state, "au_2", "Bob")
    assert ei.value.status == 409


async def test_confirm_replay_idempotent_and_expired_410(hub, conn, settings):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    state = await _guide_state(hub, fake)
    await hub.binding_flow.confirm(state, "au_1", "Alice")
    # Same user replaying a used state -> idempotent True
    assert await hub.binding_flow.confirm(state, "au_1", "Alice") is True

    # Expired state for a never-bound identity -> 410
    await db.run(conn, "UPDATE binding_states SET expires_at=0 WHERE state_hash!="
                 "(SELECT state_hash FROM binding_states LIMIT 1)")  # no-op safety
    # Mint a fresh state, expire it, then confirm
    state2 = await hub.binding_flow._state_for("simple_chat", "bob")
    await db.run(conn, "UPDATE binding_states SET expires_at=0 WHERE channel_user_id='bob'")
    with pytest.raises(ApiError) as ei:
        await hub.binding_flow.confirm(state2, "au_9", "Nobody")
    assert ei.value.status == 410


async def test_confirm_notifies_other_channels(hub, conn):
    fake_a = FakeAdapter("chan_a")
    fake_b = FakeAdapter("chan_b")
    hub.register(fake_a)
    hub.register(fake_b)
    await bindings.create(conn, "chan_a", "u1", "au_1", "Alice")
    state = await hub.binding_flow._state_for("chan_b", "u2")
    await hub.binding_flow.confirm(state, "au_1", "Alice")
    # chan_a (already bound) gets the "new channel bound" notice
    assert any("新增了渠道绑定" in t for t in fake_a.texts())
    # chan_b gets the bound confirmation
    assert any("已绑定" in t for t in fake_b.texts())


async def test_unbind_by_channel_and_all(hub, conn):
    await bindings.create(conn, "chan_a", "u1", "au_1")
    await bindings.create(conn, "chan_b", "u2", "au_1")
    remaining = await hub.binding_flow.unbind("au_1", "chan_a", "admin")
    assert remaining == 1
    assert await bindings.get_active(conn, "chan_a", "u1") is None
    assert await bindings.get_active(conn, "chan_b", "u2") is not None

    remaining = await hub.binding_flow.unbind("au_1", None, "offboarding")
    assert remaining == 0
    assert await bindings.count_active(conn, "au_1") == 0


async def test_unbind_unknown_channel_404(hub, conn):
    with pytest.raises(ApiError) as ei:
        await hub.binding_flow.unbind("au_1", "chan_x", "admin")
    assert ei.value.status == 404