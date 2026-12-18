import json
import time
from datetime import datetime, timezone

import pytest

from agent_core import db
from common import signing

pytestmark = pytest.mark.anyio

MSG = lambda uid: {"agent_user_id": uid, "message_id": "m1",
                   "context": {"conversation_id": "c1", "scope": "direct", "channel_metadata": {}},
                   "content": "hi", "attachments": []}


async def count(env, where="1=1"):
    return (await db.fetchone(env.core.conn, f"SELECT COUNT(*) c FROM inbox WHERE {where}"))["c"]


async def test_bad_signature_and_stale_timestamp_rejected(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    r = await env.webhook("connection", "message.received", MSG(uid), key="wrong-key")
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_signature"

    body = json.dumps({"event_id": "e1", "type": "message.received", "ts": datetime.now(timezone.utc).isoformat(),
                       "data": MSG(uid)}).encode()
    ts = str(int(time.time()) - 400)
    r = await env.client.post("/webhooks/connection", content=body,
                              headers={"X-Timestamp": ts, "X-Signature": signing.sign(env.core.s.k_conn_to_core, ts, body)})
    assert r.status_code == 401
    assert await count(env) == 0


async def test_duplicate_event_processed_once(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    for _ in range(3):
        r = await env.webhook("connection", "message.received", MSG(uid), event_id="dup1")
        assert r.status_code == 202
    await env.settle()
    assert await count(env) == 1
    assert len(env.conn.to(uid)) == 1


async def test_type_must_belong_to_endpoint(env):
    await env.bind("zhangsan")
    r = await env.webhook("internal", "message.received", MSG(env.users["zhangsan"]))
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"
    r = await env.webhook("connection", "approval.created", {"approval_id": "ap_1", "version": 1,
                                                             "approver_uid": "lisi", "applicant_uid": "x"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"


async def test_invalid_data_rejected_before_enqueue(env):
    r = await env.webhook("connection", "message.received", {"agent_user_id": "u_x"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    assert await count(env) == 0


async def test_unmapped_internal_event_is_ignored_not_error(env):
    r = await env.webhook("internal", "approval.created", {"approval_id": "ap_1001", "version": 1,
                                                           "approver_uid": "lisi", "applicant_uid": "zhangsan"})
    assert r.status_code == 202
    await env.settle()
    assert await count(env, "status='ignored'") == 1
    assert env.conn.messages == {}


async def test_unknown_agent_user_from_connection_is_ignored(env):
    r = await env.webhook("connection", "message.received", MSG("u_doesnotexist"))
    assert r.status_code == 202
    assert await count(env, "status='ignored'") == 1


async def test_webhook_does_not_wait_for_agent_run(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    import asyncio

    gate = asyncio.Event()

    async def slow(messages, tools):
        await gate.wait()
        from agent_core.llm.mock import text
        return text("done")

    env.llm.script.append(slow)
    r = await env.webhook("connection", "message.received", MSG(uid))
    assert r.status_code == 202  # returned while the run has not even started or finished
    gate.set()
    await env.settle()
