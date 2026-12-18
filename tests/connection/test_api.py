"""C3 ops API: signature enforcement and endpoint behavior over HTTP."""

import json
import re

import pytest

from common import signing
from connection import bindings, db
from connection.adapters.base import ChannelInbound

from tests.connection.conftest import FakeAdapter, K_CORE, signed_headers

pytestmark = pytest.mark.anyio


def _body(obj: dict) -> bytes:
    return json.dumps(obj).encode()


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


async def _bind_via_guide(hub, fake, uid="alice", agent="au_1"):
    await hub.on_inbound(ChannelInbound(
        channel="simple_chat", channel_user_id=uid, channel_message_id="cm1",
        conversation_ref=f"chat:{uid}", scope="direct", text="hi", metadata={}))
    return re.search(r"state=([\w-]+)", fake.texts()[0]).group(1)


async def test_messages_end_to_end(client, hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    state = await _bind_via_guide(hub, fake)

    body = _body({"state": state, "agent_user_id": "au_1",
                  "display": {"name": "Alice", "department": None}})
    r = await client.post("/bindings/confirm", content=body, headers=signed_headers(K_CORE, body))
    assert r.status_code == 200 and r.json() == {"bound": True}

    body = _body({"msg_id": "m1", "to": "au_1",
                  "message": {"type": "text", "text": "hello"},
                  "delivery": {"mode": "push", "must_deliver": False}})
    r = await client.post("/messages", content=body, headers=signed_headers(K_CORE, body))
    assert r.status_code == 200
    resp = r.json()
    assert resp["status"] == "delivered"
    assert resp["msg_id"] == "m1"
    assert resp["message_ref"].startswith("mr_")
    assert resp["deliveries"][0]["channel"] == "simple_chat"

    # update through the API
    body = _body({"seq": 2, "message": {"type": "text", "text": "hello v2"}})
    r = await client.put(f"/messages/{resp['message_ref']}", content=body,
                         headers=signed_headers(K_CORE, body))
    assert r.status_code == 200 and r.json() == {"applied": True}


async def test_messages_no_binding_404(client, hub):
    body = _body({"msg_id": "m1", "to": "ghost", "message": {"type": "text", "text": "hi"}})
    r = await client.post("/messages", content=body, headers=signed_headers(K_CORE, body))
    assert r.status_code == 404
    assert r.json()["error"]["details"]["reason"] == "no_binding"


async def test_unbind_endpoint(client, hub, conn):
    fake = FakeAdapter("simple_chat")
    hub.register(fake)
    state = await _bind_via_guide(hub, fake, uid="alice")
    body = _body({"state": state, "agent_user_id": "au_1", "display": {"name": "Alice"}})
    r = await client.post("/bindings/confirm", content=body, headers=signed_headers(K_CORE, body))
    assert r.status_code == 200
    await bindings.create(conn, "chan_other", "uo", "au_1")

    body = _body({"agent_user_id": "au_1", "channel": "simple_chat", "reason": "admin"})
    r = await client.post("/bindings/unbind", content=body, headers=signed_headers(K_CORE, body))
    assert r.status_code == 200
    assert r.json() == {"remaining_bindings": 1}

    body = _body({"agent_user_id": "au_1", "channel": None, "reason": "offboarding"})
    r = await client.post("/bindings/unbind", content=body, headers=signed_headers(K_CORE, body))
    assert r.json() == {"remaining_bindings": 0}


async def test_confirm_unknown_state_404(client):
    body = _body({"state": "bogus", "agent_user_id": "au_1", "display": {"name": "X"}})
    r = await client.post("/bindings/confirm", content=body, headers=signed_headers(K_CORE, body))
    assert r.status_code == 404