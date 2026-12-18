"""Mapping A (channel identity <-> agent_user_id) and the binding lifecycle."""

import pytest

from common.errors import ApiError
from connection import bindings, conversations, db


pytestmark = pytest.mark.anyio


async def test_create_and_lookup(conn):
    await bindings.create(conn, "simple_chat", "alice", "au_1", "Alice")
    row = await bindings.get_active(conn, "simple_chat", "alice")
    assert row is not None
    assert row["agent_user_id"] == "au_1"
    assert row["status"] == "active"
    assert row["priority"] == 0


async def test_one_active_binding_per_identity(conn):
    await bindings.create(conn, "simple_chat", "alice", "au_1", "Alice")
    try:
        await bindings.create(conn, "simple_chat", "alice", "au_2", "Bob")
        pytest.fail("second active binding for the same identity must be rejected")
    except Exception:
        pass
    row = await bindings.get_active(conn, "simple_chat", "alice")
    assert row["agent_user_id"] == "au_1"


async def test_priority_ordering_and_list(conn):
    await bindings.create(conn, "chan_a", "u1", "au_1")
    await bindings.create(conn, "chan_b", "u2", "au_1")
    rows = await bindings.list_active(conn, "au_1")
    assert [r["channel"] for r in rows] == ["chan_a", "chan_b"]
    assert [r["priority"] for r in rows] == [0, 1]


async def test_unbind_one_deactivates_and_drops_conversations(conn):
    await bindings.create(conn, "simple_chat", "alice", "au_1")
    cid = await conversations.upsert(conn, "simple_chat", "alice", "au_1", "chat:alice", "direct", {})
    assert await bindings.unbind_one(conn, "simple_chat", "alice") is True
    assert await bindings.get_active(conn, "simple_chat", "alice") is None
    assert await conversations.get(conn, cid) is None
    # history rows survive; only the route is removed
    assert await bindings.unbind_one(conn, "simple_chat", "alice") is False


async def test_unbind_all(conn):
    await bindings.create(conn, "chan_a", "u1", "au_1")
    await bindings.create(conn, "chan_b", "u2", "au_1")
    await bindings.create(conn, "chan_c", "u3", "au_2")
    assert await bindings.unbind_all(conn, "au_1") == 2
    assert await bindings.count_active(conn, "au_1") == 0
    assert await bindings.count_active(conn, "au_2") == 1


async def test_no_plaintext_secrets_in_db(conn):
    """binding_states must store only SHA-256 hashes."""
    from connection.binding_flow import BindingFlow
    from connection.hub import ConnectionHub
    hub = ConnectionHub.__new__(ConnectionHub)  # not used; we only need the flow's hashing
    from connection.config import Settings
    flow = BindingFlow(Settings(), conn, None)
    state = await flow._state_for("simple_chat", "alice")
    rows = await db.fetchall(conn, "SELECT state_hash FROM binding_states")
    assert len(rows) == 1
    assert state not in rows[0]["state_hash"]
    import hashlib
    assert rows[0]["state_hash"] == hashlib.sha256(state.encode()).hexdigest()