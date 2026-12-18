"""Outbound channel selection, idempotency, and message update semantics."""

import pytest

from common.errors import ApiError
from common.models import (Delivery, SendContext, SendMessageRequest, TextMessage,
                           UpdateMessageRequest)
from connection import bindings, conversations, db

from tests.connection.conftest import FakeAdapter

pytestmark = pytest.mark.anyio


def _req(msg_id="m1", to="au_1", text="hello", context=None, delivery=None):
    return SendMessageRequest(msg_id=msg_id, to=to, message=TextMessage(type="text", text=text),
                              context=context, delivery=delivery or Delivery())


async def test_push_priority_first_success_stops(hub, conn):
    a = FakeAdapter("chan_a")
    b = FakeAdapter("chan_b")
    hub.register(a)
    hub.register(b)
    await bindings.create(conn, "chan_a", "u1", "au_1")  # priority 0
    await bindings.create(conn, "chan_b", "u2", "au_1")  # priority 1

    resp = await hub.router.send(_req())
    assert resp.status == "delivered"
    assert [d.channel for d in resp.deliveries] == ["chan_a"]
    assert len(a.sent) == 1 and len(b.sent) == 0


async def test_push_falls_back_on_failure(hub, conn):
    a = FakeAdapter("chan_a", fail=True)
    b = FakeAdapter("chan_b")
    hub.register(a)
    hub.register(b)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    await bindings.create(conn, "chan_b", "u2", "au_1")

    resp = await hub.router.send(_req())
    assert resp.status == "delivered"
    assert [d.status for d in resp.deliveries] == ["failed", "delivered"]
    assert len(b.sent) == 1


async def test_must_deliver_hits_all_channels(hub, conn):
    a = FakeAdapter("chan_a")
    b = FakeAdapter("chan_b")
    hub.register(a)
    hub.register(b)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    await bindings.create(conn, "chan_b", "u2", "au_1")

    resp = await hub.router.send(_req(delivery=Delivery(mode="push", must_deliver=True)))
    assert resp.status == "delivered"
    assert len(resp.deliveries) == 2
    assert len(a.sent) == 1 and len(b.sent) == 1


async def test_no_binding_404(hub, conn):
    with pytest.raises(ApiError) as ei:
        await hub.router.send(_req(to="nobody"))
    assert ei.value.status == 404
    assert ei.value.details.get("reason") == "no_binding"


async def test_all_channels_fail_status_failed(hub, conn):
    a = FakeAdapter("chan_a", fail=True)
    hub.register(a)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    resp = await hub.router.send(_req())
    assert resp.status == "failed"
    assert resp.deliveries[0].status == "failed"


async def test_msg_id_idempotent(hub, conn):
    a = FakeAdapter("chan_a")
    hub.register(a)
    await bindings.create(conn, "chan_a", "u1", "au_1")

    r1 = await hub.router.send(_req(msg_id="dup"))
    r2 = await hub.router.send(_req(msg_id="dup"))
    assert r1.message_ref == r2.message_ref
    assert len(a.sent) == 1


async def test_reply_mode_uses_conversation_channel_first(hub, conn):
    a = FakeAdapter("chan_a")
    b = FakeAdapter("chan_b")
    hub.register(a)
    hub.register(b)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    await bindings.create(conn, "chan_b", "u2", "au_1")
    cid = await conversations.upsert(conn, "chan_b", "u2", "au_1", "ref:b", "direct", {})

    resp = await hub.router.send(_req(context=SendContext(conversation_id=cid),
                                      delivery=Delivery(mode="reply")))
    assert resp.deliveries[0].channel == "chan_b"
    assert len(b.sent) == 1 and len(a.sent) == 0
    # the conversation target carries the conversation_ref
    target = b.sent[0][0]
    assert target.conversation_ref == "ref:b"


async def test_reply_mode_falls_back_when_conversation_channel_unbound(hub, conn):
    a = FakeAdapter("chan_a")
    hub.register(a)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    # conversation exists but its channel identity is no longer bound
    await bindings.create(conn, "chan_gone", "ux", "au_1")
    await conversations.upsert(conn, "chan_gone", "ux", "au_1", "ref:x", "direct", {})
    await bindings.unbind_one(conn, "chan_gone", "ux")  # deactivates the binding, deletes routes
    cid = await conversations.upsert(conn, "chan_gone", "ux", "au_1", "ref:x", "direct", {})

    resp = await hub.router.send(_req(context=SendContext(conversation_id=cid),
                                      delivery=Delivery(mode="reply")))
    assert resp.deliveries[0].channel == "chan_a"


async def test_reply_mode_ignores_foreign_conversation(hub, conn):
    a = FakeAdapter("chan_a")
    hub.register(a)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    # conversation belongs to a different agent user
    cid = await conversations.upsert(conn, "chan_other", "uo", "au_2", "ref:o", "direct", {})
    await bindings.create(conn, "chan_other", "uo", "au_2")

    resp = await hub.router.send(_req(context=SendContext(conversation_id=cid),
                                      delivery=Delivery(mode="reply")))
    assert resp.deliveries[0].channel == "chan_a"


async def test_update_seq_semantics(hub, conn):
    a = FakeAdapter("chan_a", supports_update=True)
    hub.register(a)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    resp = await hub.router.send(_req())
    ref = resp.message_ref

    # stale seq (<= last_seq=1) is a no-op
    assert await hub.router.update(ref, 1, TextMessage(type="text", text="stale")) == {"applied": False}
    assert a.updates == []

    # newer seq applies and calls adapter.update
    assert await hub.router.update(ref, 2, TextMessage(type="text", text="v2")) == {"applied": True}
    assert len(a.updates) == 1
    row = await db.fetchone(conn, "SELECT last_seq FROM message_refs WHERE message_ref=?", ref)
    assert row["last_seq"] == 2


async def test_update_downgrades_to_send_without_support(hub, conn):
    a = FakeAdapter("chan_a", supports_update=False)
    hub.register(a)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    resp = await hub.router.send(_req())
    assert await hub.router.update(resp.message_ref, 2, TextMessage(type="text", text="v2")) == {"applied": True}
    assert a.updates == []
    assert len(a.sent) == 2  # original + appended send


async def test_update_unknown_ref_404(hub, conn):
    with pytest.raises(ApiError) as ei:
        await hub.router.update("mr_nope", 1, TextMessage(type="text", text="x"))
    assert ei.value.status == 404


async def test_delivery_record_visible_during_push(hub, conn):
    """Regression: the delivery record must be committed *before* the push,
    so a client acting on the message immediately (card button click) never
    races an unknown message_ref."""
    observed = []

    class ProbeAdapter(FakeAdapter):
        async def send(self, target, message, *, message_ref=None):
            row = await db.fetchone(
                conn, "SELECT 1 FROM message_deliveries WHERE message_ref=? AND channel_user_id=?",
                message_ref, target.channel_user_id)
            observed.append(row is not None)
            return await super().send(target, message, message_ref=message_ref)

    a = ProbeAdapter("chan_a")
    hub.register(a)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    resp = await hub.router.send(_req())
    assert resp.status == "delivered"
    assert observed == [True]  # record already present while pushing


async def test_failed_send_leaves_no_delivery_record(hub, conn):
    a = FakeAdapter("chan_a", fail=True)
    hub.register(a)
    await bindings.create(conn, "chan_a", "u1", "au_1")
    resp = await hub.router.send(_req())
    assert resp.status == "failed"
    row = await db.fetchone(conn, "SELECT 1 FROM message_deliveries WHERE message_ref=?",
                            resp.message_ref)
    assert row is None