"""C3 ops API (back -> front): signature enforcement and endpoint behavior."""

import json

import pytest

from common import signing
from gateway import conversations, db
from gateway.adapters.base import ChannelInbound

from tests.gateway.conftest import FakeAdapter, K_BACK_TO_FRONT, signed_headers

pytestmark = pytest.mark.anyio


def _body(obj: dict) -> bytes:
    return json.dumps(obj).encode()


def _post(client, path, obj, key=K_BACK_TO_FRONT):
    body = _body(obj)
    return client.post(path, content=body, headers=signed_headers(key, body))


def _put(client, path, obj, key=K_BACK_TO_FRONT):
    body = _body(obj)
    return client.put(path, content=body, headers=signed_headers(key, body))


async def test_unsigned_messages_rejected(client):
    r = await client.post("/messages", content=b"{}", headers={"Content-Type": "application/json"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_signature"


async def test_wrong_key_rejected(client):
    body = _body({"msg_id": "m1", "to": "au_1", "message": {"type": "text", "text": "hi"}})
    headers = signing.make_headers("wrong-key", body)
    headers["Content-Type"] = "application/json"
    r = await client.post("/messages", content=body, headers=headers)
    assert r.status_code == 401


async def test_messages_push_to_target(client, hub):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    obj = {"msg_id": "m1", "to": "au_1",
           "message": {"type": "text", "text": "hello"},
           "delivery": {"mode": "push", "must_deliver": False},
           "targets": [{"channel": "simple_chat", "channel_user_id": "alice"}]}
    r = await _post(client, "/messages", obj)
    assert r.status_code == 200
    resp = r.json()
    assert resp["status"] == "delivered"
    assert resp["msg_id"] == "m1"
    assert resp["message_ref"].startswith("mr_")
    assert resp["deliveries"][0]["channel"] == "simple_chat"
    assert fake.texts() == ["hello"]

    # update through the API (initial send occupies seq=1)
    r = await _put(client, f"/messages/{resp['message_ref']}",
                   {"seq": 2, "message": {"type": "text", "text": "hello v2"}})
    assert r.status_code == 200 and r.json() == {"applied": True}


async def test_messages_idempotent_msg_id(client, hub):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    obj = {"msg_id": "m1", "to": "au_1", "message": {"type": "text", "text": "hello"},
           "targets": [{"channel": "simple_chat", "channel_user_id": "alice"}]}
    r1 = await _post(client, "/messages", obj)
    r2 = await _post(client, "/messages", obj)
    assert r1.json() == r2.json()
    assert len(fake.sent) == 1  # cached response, no second delivery


async def test_messages_reply_mode_uses_conversation(client, hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    cid = await conversations.upsert(conn, "simple_chat", "alice", "chat:alice", "direct", {})
    obj = {"msg_id": "m1", "to": "au_1", "message": {"type": "text", "text": "hi"},
           "context": {"conversation_id": cid},
           "delivery": {"mode": "reply", "must_deliver": False},
           "targets": [{"channel": "simple_chat", "channel_user_id": "alice"}]}
    r = await _post(client, "/messages", obj)
    assert r.json()["status"] == "delivered"
    assert fake.sent[0][0].conversation_ref == "chat:alice"


async def test_messages_no_target_fails(client, hub):
    obj = {"msg_id": "m1", "to": "ghost", "message": {"type": "text", "text": "hi"},
           "targets": []}
    r = await _post(client, "/messages", obj)
    assert r.status_code == 200
    assert r.json()["status"] == "failed"


async def test_purge_conversations(client, hub, conn):
    await conversations.upsert(conn, "simple_chat", "alice", "chat:alice", "direct", {})
    r = await _post(client, "/conversations/purge",
                    {"channel": "simple_chat", "channel_user_id": "alice"})
    assert r.status_code == 200
    assert r.json()["removed"] == 1


async def test_inbound_enqueues_to_back(client, hub, conn):
    """Inbound messages are queued for gateway-back, not answered by the front."""
    await hub.on_inbound(ChannelInbound(
        channel="simple_chat", channel_user_id="alice", channel_message_id="cm1",
        conversation_ref="chat:alice", scope="direct", text="hi", metadata={}))
    rows = await db.fetchall(conn, "SELECT route_key, type, data_json FROM hub_outbox")
    assert len(rows) == 1
    assert rows[0]["route_key"] == "simple_chat:alice"
    assert rows[0]["type"] == "inbound.message"
    data = json.loads(rows[0]["data_json"])
    assert data["channel_user_id"] == "alice"
    assert data["text"] == "hi"
    assert data["conversation_id"].startswith("c_")