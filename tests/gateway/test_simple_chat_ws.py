"""simple_chat adapter: WS protocol, replay, isolation — end-to-end via TestClient.

These tests are synchronous on purpose: starlette's TestClient runs the app in
its own event loop, so the DB connection is created inside that loop.
"""

import json

import pytest
from starlette.testclient import TestClient

from common import signing
from gateway import back_client
from gateway.app import create_app
from gateway.config import Settings

K_BACK_TO_FRONT = "dev-only-back-to-front-key"

# Binding state lives in gateway-back now (docs/13 §4); the ready frame asks
# back over REST. Stub it with a module-level set instead of real HTTP.
BOUND: set[str] = set()


async def _fake_binding_status(self, channel, channel_user_id):
    return channel_user_id in BOUND


@pytest.fixture(autouse=True)
def _stub_binding_status(monkeypatch):
    """Patch only for this module's tests; never leak into other modules."""
    monkeypatch.setattr(back_client.BackOutbox, "binding_status", _fake_binding_status)


def make_client(tmp_path, **kw) -> TestClient:
    BOUND.clear()  # module-level stub state must not leak between tests
    s = Settings(db_path=str(tmp_path / "ws.db"), background=False,
                 back_webhook="http://back.test/webhooks/front",
                 back_api_url="http://back.test", **kw)
    return TestClient(create_app(s))


def signed_post(client, path: str, payload: dict):
    body = json.dumps(payload).encode()
    headers = signing.make_headers(K_BACK_TO_FRONT, body)
    headers["Content-Type"] = "application/json"
    return client.post(path, content=body, headers=headers)


def register(client, username="alice", password="secret123"):
    r = client.post("/chat/register", json={"username": username, "password": password})
    assert r.status_code == 201, r.text
    return username


def login(client, username="alice", password="secret123"):
    r = client.post("/chat/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def connect(client, token, hello=None):
    """Open a WS, send hello (carrying the token per docs/04), return the session."""
    ws = client.websocket_connect("/chat/ws")
    ws.__enter__()
    default = {"kind": "hello", "token": token}
    ws.send_text(json.dumps(hello if hello is not None else default))
    return ws


def recv(ws, kind=None):
    """Receive frames until one matches `kind`; returns the frame or a close marker."""
    while True:
        msg = ws.receive()
        if msg["type"] == "websocket.close":
            return {"kind": "__close__", "code": msg.get("code")}
        frame = json.loads(msg["text"])
        if kind is None or frame.get("kind") == kind:
            return frame


def bind_alice(client, token):
    """Mark alice as bound in the stubbed back; returns the agent user's token state."""
    ws = connect(client, token)
    assert recv(ws, "ready")["bound"] is False
    BOUND.add("alice")
    ws.__exit__(None, None, None)
    return "au_1"


def send_message(client, token, text, msg_id="m1", to="au_1"):
    return signed_post(client, "/messages",
                       {"msg_id": msg_id, "to": to, "message": {"type": "text", "text": text},
                        "delivery": {"mode": "push", "must_deliver": False},
                        "targets": [{"channel": "simple_chat", "channel_user_id": "alice"}]})


def send_card(client, token, msg_id, to="au_1", expires_in=600):
    from datetime import datetime, timedelta, timezone
    expires = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    return signed_post(client, "/messages", {
        "msg_id": msg_id, "to": to,
        "targets": [{"channel": "simple_chat", "channel_user_id": "alice"}],
        "message": {"type": "confirm_request", "action_token": "tok_" + msg_id,
                    "title": "审批确认", "summary": "采购办公电脑",
                    "details": [{"label": "金额", "value": "¥12,000.00"}],
                    "actions": [{"id": "approve", "label": "同意", "style": "primary"},
                                {"id": "reject", "label": "拒绝", "style": "danger"}],
                    "expires_at": expires.isoformat()},
        "delivery": {"mode": "push", "must_deliver": False}})


def test_hello_timeout(tmp_path):
    with make_client(tmp_path) as client:
        ws = client.websocket_connect("/chat/ws")
        ws.__enter__()
        # no frame sent: server closes with 4408 after the 5s window
        frame = recv(ws)
        assert frame == {"kind": "__close__", "code": 4408}
        ws.__exit__(None, None, None)


def test_invalid_token_closed(tmp_path):
    with make_client(tmp_path) as client:
        ws = client.websocket_connect("/chat/ws")
        ws.__enter__()
        ws.send_text(json.dumps({"kind": "hello", "token": "bogus"}))
        frame = recv(ws)
        assert frame == {"kind": "__close__", "code": 4401}
        ws.__exit__(None, None, None)


def test_logout_invalidates_session_server_side(tmp_path):
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        r = client.get("/chat/history", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        r = client.post("/chat/logout", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200 and r.json() == {"ok": True}
        # session row is gone: history and new WS handshakes both fail
        r = client.get("/chat/history", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401
        ws = client.websocket_connect("/chat/ws")
        ws.__enter__()
        ws.send_text(json.dumps({"kind": "hello", "token": token}))
        assert recv(ws) == {"kind": "__close__", "code": 4401}
        ws.__exit__(None, None, None)
        # idempotent: unknown or missing token still succeeds
        assert client.post("/chat/logout", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        assert client.post("/chat/logout").status_code == 200


def test_token_in_url_is_ignored(tmp_path):
    """docs/04: auth comes from the hello frame, never from the query string."""
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        ws = client.websocket_connect(f"/chat/ws?token={token}")
        ws.__enter__()
        ws.send_text(json.dumps({"kind": "hello"}))  # no token in the frame
        frame = recv(ws)
        assert frame == {"kind": "__close__", "code": 4401}
        ws.__exit__(None, None, None)


def test_first_frame_must_be_hello(tmp_path):
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        ws = client.websocket_connect("/chat/ws")
        ws.__enter__()
        ws.send_text(json.dumps({"kind": "ping"}))
        frame = recv(ws)
        assert frame == {"kind": "__close__", "code": 4400}
        ws.__exit__(None, None, None)


def test_ready_and_bind_flow(tmp_path):
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        ws = connect(client, token)
        ready = recv(ws, "ready")
        assert ready == {"kind": "ready", "channel_user_id": "alice", "bound": False}
        ws.__exit__(None, None, None)

        # after binding, a fresh connection reports bound=True
        bind_alice(client, token)
        ws2 = connect(client, token)
        assert recv(ws2, "ready")["bound"] is True
        ws2.__exit__(None, None, None)


def test_offline_replay_and_last_seen_cursor(tmp_path):
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        bind_alice(client, token)

        # message sent while offline -> delivered=0 -> replayed on connect
        r = send_message(client, token, "离线消息", msg_id="m_off")
        assert r.json()["status"] == "delivered"

        ws = connect(client, token)
        recv(ws, "ready")
        f = recv(ws, "message")
        assert f["text"] == "离线消息"
        msg_id = f["id"]
        ws.__exit__(None, None, None)

        # with the cursor at that message: no replay; the next frame is a fresh message
        ws2 = connect(client, token, hello={"kind": "hello", "token": token, "last_seen_id": msg_id})
        recv(ws2, "ready")
        send_message(client, token, "新消息", msg_id="m_new")
        assert recv(ws2, "message")["text"] == "新消息"
        ws2.__exit__(None, None, None)


def test_online_delivery_marks_delivered_no_replay(tmp_path):
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        bind_alice(client, token)

        ws = connect(client, token)
        recv(ws, "ready")
        send_message(client, token, "在线消息", msg_id="m_on")
        f = recv(ws, "message")
        assert f["text"] == "在线消息"
        live_id = f["id"]

        # reconnect without cursor: delivered=1 so nothing replays
        ws2 = connect(client, token)
        recv(ws2, "ready")
        ws2.send_text(json.dumps({"kind": "ping"}))
        assert recv(ws2, "pong") is not None

        # reconnect with cursor before the message: it replays (id > last_seen)
        ws3 = connect(client, token, hello={"kind": "hello", "token": token, "last_seen_id": live_id - 1})
        recv(ws3, "ready")
        assert recv(ws3, "message")["text"] == "在线消息"
        for w in (ws, ws2, ws3):
            w.__exit__(None, None, None)


def test_multi_connection_both_receive(tmp_path):
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        bind_alice(client, token)

        ws1 = connect(client, token)
        ws2 = connect(client, token)
        recv(ws1, "ready")
        recv(ws2, "ready")
        send_message(client, token, "多端消息", msg_id="m_multi")
        assert recv(ws1, "message")["text"] == "多端消息"
        assert recv(ws2, "message")["text"] == "多端消息"
        ws1.__exit__(None, None, None)
        ws2.__exit__(None, None, None)


def test_forged_message_ref_rejected(tmp_path):
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        bind_alice(client, token)
        ws = connect(client, token)
        recv(ws, "ready")
        ws.send_text(json.dumps({"kind": "action", "message_ref": "mr_forged",
                                 "action_id": "approve", "action_token": "t"}))
        assert recv(ws, "error")["code"] == "unknown_message_ref"
        ws.__exit__(None, None, None)


def test_too_long_rejected(tmp_path):
    with make_client(tmp_path, chat_max_text=64) as client:
        register(client)
        token = login(client)
        ws = connect(client, token)
        recv(ws, "ready")
        ws.send_text(json.dumps({"kind": "message", "text": "x" * 100}))
        assert recv(ws, "error")["code"] == "too_long"
        ws.__exit__(None, None, None)


def test_account_isolation(tmp_path):
    with make_client(tmp_path) as client:
        register(client, "alice")
        register(client, "bob")
        ta = login(client, "alice")
        tb = login(client, "bob")
        bind_alice(client, ta)

        # bob sends a message; alice must not see anything
        wsb = connect(client, tb)
        recv(wsb, "ready")
        wsa = connect(client, ta)
        recv(wsa, "ready")
        wsb.send_text(json.dumps({"kind": "message", "text": "bob的消息"}))
        assert recv(wsb, "ack") is not None

        # alice's history contains only her own frames
        r = client.get("/chat/history", headers={"Authorization": f"Bearer {ta}"})
        texts = [m["text"] for m in r.json()["messages"]]
        assert "bob的消息" not in texts
        r = client.get("/chat/history", headers={"Authorization": f"Bearer {tb}"})
        assert "bob的消息" in [m["text"] for m in r.json()["messages"]]

        wsa.__exit__(None, None, None)
        wsb.__exit__(None, None, None)


def test_unbind_command(tmp_path):
    """/unbind is normalized into an ordinary inbound.message for gateway-back."""
    import sqlite3
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        bind_alice(client, token)

        ws = connect(client, token)
        assert recv(ws, "ready")["bound"] is True
        ws.send_text(json.dumps({"kind": "message", "text": "/unbind"}))
        assert recv(ws, "ack") is not None

        # The ack is pushed before on_command enqueues; poll for the outbox row.
        import time
        deadline = time.monotonic() + 3
        rows: list = []
        while time.monotonic() < deadline:
            conn = sqlite3.connect(str(tmp_path / "ws.db"))
            rows = conn.execute("SELECT type, data_json FROM hub_outbox").fetchall()
            conn.close()
            if rows:
                break
            time.sleep(0.05)
        ws.__exit__(None, None, None)
        assert any(t == "inbound.message" and json.loads(d)["text"] == "/unbind"
                   for t, d in rows)


def test_history_pagination(tmp_path):
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        bind_alice(client, token)
        for i in range(3):
            send_message(client, token, f"msg{i}", msg_id=f"m{i}")

        r = client.get("/chat/history", headers={"Authorization": f"Bearer {token}"})
        msgs = r.json()["messages"]
        texts = [m["text"] for m in msgs]
        # newest first; the three sent messages lead
        assert texts[:3] == ["msg2", "msg1", "msg0"]
        first_id = msgs[0]["id"]

        r = client.get(f"/chat/history?before_id={first_id}",
                       headers={"Authorization": f"Bearer {token}"})
        assert [m["text"] for m in r.json()["messages"]][:2] == ["msg1", "msg0"]

        r = client.get("/chat/history")
        assert r.status_code == 401


def test_card_rendering_and_update(tmp_path):
    """confirm_request arrives as a card frame; action_result replaces it via update."""
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        bind_alice(client, token)

        ws = connect(client, token)
        recv(ws, "ready")

        r = send_card(client, token, "m_card")
        assert r.json()["status"] == "delivered"
        ref = r.json()["message_ref"]
        card = recv(ws, "card")
        assert card["title"] == "审批确认"
        assert card["summary"] == "采购办公电脑"
        assert card["details"] == [{"label": "金额", "value": "¥12,000.00"}]
        assert [a["id"] for a in card["actions"]] == ["approve", "reject"]
        assert card["actions"][0]["style"] == "primary"
        assert card["expires_at"] is not None
        assert card["message_ref"] == ref
        assert card["action_token"]  # client needs it to click (docs/00 §5)

        # control plane updates the card to a result (docs/04 §2.4: buttons disappear).
        # initial send occupies last_seq=1, so the first update uses seq=2 (docs/00 §5.2).
        body = json.dumps({"seq": 2, "message": {"type": "action_result", "status": "success",
                                                 "text": "已同意"}}).encode()
        headers = signing.make_headers(K_BACK_TO_FRONT, body)
        headers["Content-Type"] = "application/json"
        r = client.put(f"/messages/{ref}", content=body, headers=headers)
        assert r.status_code == 200 and r.json()["applied"] is True
        upd = recv(ws, "card_update")
        assert upd["status"] == "success"
        assert upd["text"] == "已同意"
        assert upd["message_ref"] == ref
        ws.__exit__(None, None, None)

        # history shows each row's current state (docs/04 §4.2: history merges
        # with the live stream by id); the card row was updated in place, so it
        # now reconstructs as card_update — not the original card.
        r = client.get("/chat/history", headers={"Authorization": f"Bearer {token}"})
        msgs = r.json()["messages"]
        kinds = [m["kind"] for m in msgs]
        assert "card_update" in kinds and "card" not in kinds
        hist = next(m for m in msgs if m.get("message_ref") == ref)
        assert hist["kind"] == "card_update"
        assert hist["status"] == "success" and hist["text"] == "已同意"
        assert hist["version"] == 2


def test_message_deleted_update_recalls_message(tmp_path):
    """A `deleted` update pushes message_deleted; history drops the recalled row."""
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        bind_alice(client, token)

        ws = connect(client, token)
        recv(ws, "ready")
        r = send_message(client, token, "正在处理…", msg_id="m_ph")
        ref = r.json()["message_ref"]
        msg = recv(ws, "message")
        assert msg["text"] == "正在处理…"

        body = json.dumps({"seq": 2, "message": {"type": "deleted"}}).encode()
        headers = signing.make_headers(K_BACK_TO_FRONT, body)
        headers["Content-Type"] = "application/json"
        r = client.put(f"/messages/{ref}", content=body, headers=headers)
        assert r.status_code == 200 and r.json()["applied"] is True
        dele = recv(ws, "message_deleted")
        assert dele["id"] == msg["id"]
        ws.__exit__(None, None, None)

        r = client.get("/chat/history", headers={"Authorization": f"Bearer {token}"})
        msgs = r.json()["messages"]
        assert any(m["kind"] == "message_deleted" for m in msgs)
        assert all(m.get("text") != "正在处理…" for m in msgs)  # recalled row no longer renders as text


def test_client_msg_id_echoed_in_ack(tmp_path):
    with make_client(tmp_path) as client:
        register(client)
        token = login(client)
        ws = connect(client, token)
        recv(ws, "ready")
        ws.send_text(json.dumps({"kind": "message", "text": "hi", "client_msg_id": "c-42"}))
        ack = recv(ws, "ack")
        assert ack["client_msg_id"] == "c-42"
        ws.send_text(json.dumps({"kind": "message", "text": "hi2"}))
        assert recv(ws, "ack")["client_msg_id"] is None
        ws.__exit__(None, None, None)