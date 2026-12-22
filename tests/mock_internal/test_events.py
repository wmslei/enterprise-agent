import json

import httpx
import pytest

from common import signing
from mock_internal import db, users
from mock_internal.config import SYSTEM_WEBHOOK_SECRETS
from mock_internal.events import outbox

pytestmark = pytest.mark.anyio


class Receiver:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        status = self.statuses.pop(0) if self.statuses else 202
        if status == "down":
            raise httpx.ConnectError("down")
        return httpx.Response(status, json={})


async def run(conn, settings, receiver):
    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as c:
        return await outbox.process_due(conn, settings, c)


async def make_event(conn):
    await users.set_status(conn, "zhangsan", "disabled")
    return await db.fetchone(conn, "SELECT * FROM event_outbox")


async def test_delivery_is_signed_with_system_key(conn, settings):
    await make_event(conn)
    rcv = Receiver([202])
    await run(conn, settings, rcv)
    req = rcv.calls[0]
    assert req.url.path == "/webhooks/systems/oa"
    assert signing.verify(SYSTEM_WEBHOOK_SECRETS["oa"], req.headers["X-Timestamp"], req.headers["X-Signature"], req.content)
    assert not signing.verify("some-other-key", req.headers["X-Timestamp"], req.headers["X-Signature"], req.content)
    env = json.loads(req.content)
    assert env["type"] == "user.disabled" and env["data"] == {"uid": "zhangsan"} and env["event_id"].startswith("evt_")
    assert (await db.fetchone(conn, "SELECT status FROM event_outbox"))["status"] == "sent"


async def test_retry_keeps_event_id_and_recovers(conn, settings, advance):
    await make_event(conn)
    rcv = Receiver(["down", 503, 202])
    await run(conn, settings, rcv)
    row = await db.fetchone(conn, "SELECT * FROM event_outbox")
    assert row["status"] == "pending" and row["attempts"] == 1
    assert await run(conn, settings, rcv) == 0  # backoff not elapsed
    advance(2)
    await run(conn, settings, rcv)
    advance(10)
    await run(conn, settings, rcv)
    assert (await db.fetchone(conn, "SELECT status FROM event_outbox"))["status"] == "sent"
    assert len({json.loads(c.content)["event_id"] for c in rcv.calls}) == 1 and len(rcv.calls) == 3


async def test_429_is_retried_but_4xx_is_dead_and_resendable(conn, settings):
    await make_event(conn)
    await run(conn, settings, Receiver([429]))
    assert (await db.fetchone(conn, "SELECT status FROM event_outbox"))["status"] == "pending"
    await db.run(conn, "UPDATE event_outbox SET next_attempt_at=0")
    await run(conn, settings, Receiver([422]))
    row = await db.fetchone(conn, "SELECT * FROM event_outbox")
    assert row["status"] == "dead" and "422" in row["last_error"]
    assert await outbox.resend_dead(conn, row["event_id"])
    await run(conn, settings, Receiver([202]))
    assert (await db.fetchone(conn, "SELECT status FROM event_outbox"))["status"] == "sent"


async def test_dead_after_max_attempts(conn, settings):
    await make_event(conn)
    for _ in range(outbox.MAX_ATTEMPTS):
        await db.run(conn, "UPDATE event_outbox SET next_attempt_at=0 WHERE status='pending'")
        await run(conn, settings, Receiver(["down"]))
    assert (await db.fetchone(conn, "SELECT status FROM event_outbox"))["status"] == "dead"


async def test_approval_event_payload_has_ids_only(client, auth, conn):
    r = await client.post(
        "/oa/api/approvals", headers=await auth("wangwu"), json={"type": "purchase", "title": "机密标题", "amount": 1})
    row = await db.fetchone(conn, "SELECT data_json FROM event_outbox WHERE type='approval.created'")
    data = json.loads(row["data_json"])
    assert data == {"approval_id": r.json()["id"], "version": 1, "approver_uid": "lisi", "applicant_uid": "wangwu"}