"""Router: reply/push delivery semantics, conversation preference, updates."""

import pytest

from common.errors import ApiError
from common.models import (Delivery, SendContext, SendMessageRequest, TextMessage,
                           SendTarget, UpdateMessageRequest)
from gateway import conversations, db

from tests.gateway.conftest import FakeAdapter

pytestmark = pytest.mark.anyio


def _req(msg_id="m1", to="au_1", text="hi", mode="push", targets=None, context=None):
    return SendMessageRequest(
        msg_id=msg_id, to=to, message=TextMessage(type="text", text=text),
        context=context, delivery=Delivery(mode=mode),
        targets=targets or [])


def _t(channel="simple_chat", uid="alice", ref=None):
    return SendTarget(channel=channel, channel_user_id=uid,
                      conversation_ref={"ref": ref} if ref else {})


async def test_push_single_target(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    resp = await hub.router.send(_req(targets=[_t()]))
    assert resp.status == "delivered"
    assert fake.texts() == ["hi"]
    assert resp.deliveries[0].channel == "simple_chat"


async def test_push_first_success_breaks(hub, conn):
    ok = FakeAdapter("simple_chat")
    fail = FakeAdapter("feishu", fail=True)
    hub.register(ok)
    hub.register(fail)
    resp = await hub.router.send(_req(targets=[_t("feishu", "u1"), _t("simple_chat", "alice")]))
    # feishu fails first, then simple_chat succeeds -> stop
    assert resp.status == "delivered"
    assert [d.status for d in resp.deliveries] == ["failed", "delivered"]


async def test_push_all_fail(hub, conn):
    fail = FakeAdapter("simple_chat", fail=True)
    hub.register(fail)
    resp = await hub.router.send(_req(targets=[_t()]))
    assert resp.status == "failed"
    # no message_ref persisted for a fully-failed send
    assert await db.fetchone(conn, "SELECT * FROM message_refs") is None


async def test_failed_send_re_attempted_on_retry(hub, conn):
    fail = FakeAdapter("simple_chat", fail=True)
    hub.register(fail)
    req = _req(targets=[_t()])
    r1 = await hub.router.send(req)
    assert r1.status == "failed"
    # back retries the same msg_id after a failed send (docs/13 §5): the cached
    # failed response must not block the re-attempt (nothing was delivered).
    fail.fail = False
    r2 = await hub.router.send(req)
    assert r2.status == "delivered"
    assert fail.texts() == ["hi", "hi"]
    # delivered responses stay cached: no further delivery on a later retry.
    r3 = await hub.router.send(req)
    assert r3.status == "delivered"
    assert fail.texts() == ["hi", "hi"]


async def test_must_deliver_tries_all(hub, conn):
    ok = FakeAdapter("simple_chat")
    ok2 = FakeAdapter("feishu")
    hub.register(ok)
    hub.register(ok2)
    req = _req(msg_id="m_must", targets=[_t("simple_chat", "alice"), _t("feishu", "u1")])
    req.delivery = Delivery(mode="push", must_deliver=True)
    resp = await hub.router.send(req)
    assert resp.status == "delivered"
    assert len(resp.deliveries) == 2
    assert all(d.status == "delivered" for d in resp.deliveries)


async def test_reply_mode_prefers_conversation(hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    cid = await conversations.upsert(conn, "simple_chat", "alice", "chat:alice", "direct", {})
    req = _req(mode="reply", context=SendContext(conversation_id=cid),
               targets=[_t("simple_chat", "alice", "chat:alice")])
    resp = await hub.router.send(req)
    assert resp.status == "delivered"
    # conversation hit routes to the stored conversation_ref
    assert fake.sent[0][0].conversation_ref == "chat:alice"


async def test_update_advances_seq(hub, conn):
    fake = FakeAdapter("simple_chat", supports_update=True)
    hub.register(fake)
    resp = await hub.router.send(_req(targets=[_t()]))
    ref = resp.message_ref
    out = await hub.router.update(ref, 2, TextMessage(type="text", text="v2"))
    assert out == {"applied": True}
    assert fake.updates and fake.updates[0][2].text == "v2"
    # stale seq is ignored
    out = await hub.router.update(ref, 1, TextMessage(type="text", text="old"))
    assert out == {"applied": False}


async def test_update_unknown_ref_404(hub, conn):
    with pytest.raises(ApiError) as ei:
        await hub.router.update("mr_nope", 1, TextMessage(type="text", text="x"))
    assert ei.value.status == 404