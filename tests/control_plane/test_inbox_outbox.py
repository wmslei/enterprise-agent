import asyncio
import json
import time
from datetime import datetime, timezone

import pytest

from common import signing
from control_plane import db

pytestmark = pytest.mark.anyio

MSG = lambda uid: {"agent_user_id": uid, "message_id": "m1",
                   "context": {"conversation_id": "c1", "scope": "direct", "channel_metadata": {}},
                   "content": "hi", "attachments": []}


async def count(env, where="1=1"):
    return (await db.fetchone(env.hub.conn, f"SELECT COUNT(*) c FROM inbox WHERE {where}"))["c"]


# --- webhook ingestion ----------------------------------------------------------------


async def test_bad_signature_and_stale_timestamp_rejected(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    r = await env.webhook("gateway", "message.received", MSG(uid), key="wrong-key")
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_signature"

    body = json.dumps({"event_id": "e1", "type": "message.received",
                       "ts": datetime.now(timezone.utc).isoformat(), "data": MSG(uid)}).encode()
    ts = str(int(time.time()) - 400)
    r = await env.client.post("/webhooks/gateway", content=body,
                              headers={"X-Timestamp": ts,
                                       "X-Signature": signing.sign(env.hub.s.k_gateway_to_hub, ts, body)})
    assert r.status_code == 401
    assert await count(env) == 0


async def test_duplicate_event_processed_once(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    for _ in range(3):
        r = await env.webhook("gateway", "message.received", MSG(uid), event_id="dup1")
        assert r.status_code == 202
    await env.settle()
    assert await count(env) == 1
    # the fake agent received the message exactly once (no reply exists until an
    # agent event arrives, so the gateway module stays empty here)
    assert len(env.agent.messages) == 1


async def test_type_must_belong_to_endpoint(env):
    await env.bind("zhangsan")
    r = await env.webhook("oa", "message.received", MSG(env.users["zhangsan"]))
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"
    r = await env.webhook("gateway", "approval.created", {"approval_id": "ap_1", "version": 1,
                                                             "approver_uid": "lisi", "applicant_uid": "x"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"


async def test_invalid_data_rejected_before_enqueue(env):
    r = await env.webhook("gateway", "message.received", {"agent_user_id": "u_x"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    assert await count(env) == 0


async def test_unmapped_internal_event_is_ignored_not_error(env):
    r = await env.webhook("oa", "approval.created", {"approval_id": "ap_1001", "version": 1,
                                                           "approver_uid": "lisi", "applicant_uid": "zhangsan"})
    assert r.status_code == 202
    await env.settle()
    assert await count(env, "status='ignored'") == 1
    assert env.conn.messages == {}


async def test_unknown_agent_user_from_gateway_is_ignored(env):
    r = await env.webhook("gateway", "message.received", MSG("u_doesnotexist"))
    assert r.status_code == 202
    assert await count(env, "status='ignored'") == 1


async def test_webhook_does_not_wait_for_agent(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    env.agent.gate = asyncio.Event()  # agent command plane is slow/unavailable
    r = await env.webhook("gateway", "message.received", MSG(uid))
    assert r.status_code == 202  # returned without waiting for the agent call
    env.agent.gate.set()
    await env.settle()
    assert len(env.agent.messages) == 1


async def test_agent_event_without_session_is_ignored(env):
    r = await env.agent_event("message.completed", {"text": "x"}, session_id="sess_nobody")
    assert r.status_code == 202
    await env.settle()
    assert await count(env, "status='ignored'") == 1


async def test_trailing_text_suppressed_when_run_issued_a_card(env):
    """A confirm card issued during the run is the deliverable: its trailing
    message.completed is dropped (pre-split queue.py behaviour); runs without
    a card still deliver."""
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    sess = await env.hub.sessions.ensure(uid)
    await env.hub.pending.create(uid, "approval_decision", "ap_1", {}, 1, ["approve"], "run:run_card")
    r = await env.agent_event("message.completed",
                              {"message": {"type": "text", "text": "卡片已发出"}},
                              session_id=sess, run_id="run_card")
    assert r.status_code == 202
    await env.settle()
    assert env.conn.texts(uid) == []
    r = await env.agent_event("message.completed",
                              {"message": {"type": "text", "text": "你好"}},
                              session_id=sess, run_id="run_other")
    assert r.status_code == 202
    await env.settle()
    assert env.conn.texts(uid) == ["你好"]


# --- outbox -----------------------------------------------------------------


async def test_outbox_retries_with_backoff_and_same_msg_id(env, advance):
    await env.bind("lisi")
    uid = env.users["lisi"]
    env.conn.send_status = 503
    await env.hub.reply(uid, "hello")
    await env.hub.outbox.process_due()
    assert env.conn.to(uid) == []
    row = await db.fetchone(env.hub.conn, "SELECT * FROM outbox")
    assert row["status"] == "pending" and row["attempts"] == 1
    await env.hub.outbox.process_due()  # not due yet
    assert (await db.fetchone(env.hub.conn, "SELECT attempts FROM outbox"))["attempts"] == 1
    env.conn.send_status = None
    advance(2)
    await env.hub.outbox.process_due()
    (m,) = env.conn.to(uid)
    assert m["payload"]["msg_id"] == row["msg_id"]
    assert (await db.fetchone(env.hub.conn, "SELECT status FROM outbox"))["status"] == "sent"


async def test_outbox_keeps_per_user_order_with_head_of_line_blocking(env, advance):
    await env.bind("lisi")
    uid = env.users["lisi"]
    env.conn.send_status = 503
    for i in range(3):
        await env.hub.reply(uid, f"m{i}")
    await env.hub.outbox.process_due()
    assert env.conn.to(uid) == []
    env.conn.send_status = None
    advance(2)
    await env.hub.outbox.process_due()
    assert env.conn.texts(uid) == ["m0", "m1", "m2"]


async def test_outbox_dead_after_no_binding_and_audited(env):
    await env.bind("lisi")
    uid = env.users["lisi"]
    env.conn.no_binding.add(uid)
    await env.hub.reply(uid, "x")
    await env.hub.outbox.process_due()
    assert (await db.fetchone(env.hub.conn, "SELECT status FROM outbox"))["status"] == "dead"
    n = (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM audit_log WHERE action='outbox.dead'"))["c"]
    assert n == 1


async def test_outbox_dead_after_max_attempts_unblocks_queue(env, advance):
    await env.bind("lisi")
    uid = env.users["lisi"]
    env.conn.send_status = 503
    await env.hub.reply(uid, "doomed")
    for _ in range(12):
        await env.hub.outbox.process_due()
        advance(700)
    assert (await db.fetchone(env.hub.conn, "SELECT status FROM outbox"))["status"] == "dead"
    env.conn.send_status = None
    await env.hub.reply(uid, "next")
    await env.hub.outbox.process_due()
    assert env.conn.texts(uid) == ["next"]


# --- audit ------------------------------------------------------------------


async def test_audit_chain_verifies_and_detects_tampering(env):
    await env.bind("lisi")
    await env.message("lisi", "你好")
    await env.settle()
    n = (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM audit_log"))["c"]
    assert n > 0
    assert await env.hub.audit.verify() == (True, None)
    await db.run(env.hub.conn, "UPDATE audit_log SET action='x' WHERE id=(SELECT MIN(id)+1 FROM audit_log)")
    ok, bad = await env.hub.audit.verify()
    assert not ok and bad is not None


async def test_audit_never_stores_secrets(env):
    await env.bind("lisi")
    tok = await env.hub.vault.get_access_token(env.users["lisi"], "oa")
    await env.hub.audit.write(env.users["lisi"], "hub", "t", None,
                              {"access_token": tok, "ok": 1, "content": "secret text"})
    blob = json.dumps([dict(r) for r in await db.fetchall(env.hub.conn, "SELECT * FROM audit_log")],
                      default=str)
    assert tok not in blob and "secret text" not in blob