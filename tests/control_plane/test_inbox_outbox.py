"""Webhook ingestion + audit tests (docs/13 §5.6, docs/10 §8.3).

The panel receives two event edges post-split: gateway-back action clicks
(/webhooks/back, signed Envelopes) and per-system events
(/webhooks/systems/{system}). Message/outbox ingestion moved to gateway-back.
"""

import json
import time
from datetime import datetime, timezone

import pytest

from common import signing
from common.models import Envelope
from control_plane import db

pytestmark = pytest.mark.anyio

CLICK = lambda uid: {"agent_user_id": uid, "action_token": "tok_x", "action_id": "approve",
                     "context": {"conversation_id": "c1", "message_ref": "mr_x",
                                 "scope": "direct", "channel_metadata": {}}}


async def count(env, where="1=1"):
    return (await db.fetchone(env.hub.conn, f"SELECT COUNT(*) c FROM inbox WHERE {where}"))["c"]


# --- back action webhook ------------------------------------------------------------


async def test_bad_signature_and_stale_timestamp_rejected(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    r = await env.webhook("back", "action.invoked", CLICK(uid), key="wrong-key")
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_signature"

    body = Envelope(event_id="e1", type="action.invoked",
                    ts=datetime.now(timezone.utc), data=CLICK(uid)).model_dump_json().encode()
    ts = str(int(time.time()) - 400)
    r = await env.client.post("/webhooks/back", content=body,
                              headers={"X-Timestamp": ts,
                                       "X-Signature": signing.sign(env.hub.s.k_back_to_panel, ts, body)})
    assert r.status_code == 401
    assert await count(env) == 0


async def test_duplicate_event_processed_once(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    for _ in range(3):
        r = await env.webhook("back", "action.invoked", CLICK(uid), event_id="dup1")
        assert r.status_code == 202
    await env.settle()
    assert await count(env) == 1
    # the unknown token was handled exactly once (one "操作无效" reply to the user)
    assert len(env.conn.texts(uid)) == 1


async def test_missing_agent_user_id_is_ignored_and_audited(env):
    r = await env.webhook("back", "action.invoked", {**CLICK("u_x"), "agent_user_id": ""})
    assert r.status_code == 202
    await env.settle()
    assert await count(env, "status='ignored'") == 1
    n = (await db.fetchone(
        env.hub.conn, "SELECT COUNT(*) c FROM audit_log WHERE action='security.unknown_agent_user'"))["c"]
    assert n == 1


async def test_invalid_data_rejected_before_enqueue(env):
    r = await env.webhook("back", "action.invoked", {"nope": 1})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    assert await count(env) == 0


async def test_back_endpoint_rejects_other_event_types(env):
    r = await env.webhook("back", "approval.created",
                          {"approval_id": "ap_1", "version": 1, "approver_uid": "lisi",
                           "applicant_uid": "x"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"


# --- system event webhooks -----------------------------------------------------------


async def test_system_endpoint_rejects_back_event_types(env):
    r = await env.webhook("oa", "action.invoked", CLICK("u_x"))
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"


async def test_unmapped_internal_event_is_ignored_not_error(env):
    r = await env.webhook("oa", "approval.created", {"approval_id": "ap_1001", "version": 1,
                                                     "approver_uid": "lisi", "applicant_uid": "zhangsan"})
    assert r.status_code == 202
    await env.settle()
    assert await count(env, "status='ignored'") == 1
    assert env.conn.messages == {}  # nobody is mapped yet: nothing reaches the user


# --- audit ---------------------------------------------------------------------------


async def test_audit_chain_verifies_and_detects_tampering(env):
    await env.bind("lisi")
    await env.hub.audit.write(env.users["lisi"], "hub", "t.extra", None, {})
    n = (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM audit_log"))["c"]
    assert n > 1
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