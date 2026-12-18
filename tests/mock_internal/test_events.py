import json

import httpx

from common import signing
from mock_internal import users
from mock_internal.events import outbox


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


def run(conn, settings, receiver):
    with httpx.Client(transport=httpx.MockTransport(receiver)) as c:
        return outbox.process_due(conn, settings, c)


def make_event(conn):
    users.set_status(conn, "zhangsan", "disabled")
    return conn.execute("SELECT * FROM event_outbox").fetchone()


def test_delivery_is_signed_with_internal_key(conn, settings):
    make_event(conn)
    rcv = Receiver([202])
    run(conn, settings, rcv)
    req = rcv.calls[0]
    assert req.url.path == "/webhooks/internal"
    assert signing.verify(settings.k_internal_to_core, req.headers["X-Timestamp"], req.headers["X-Signature"], req.content)
    assert not signing.verify("some-other-key", req.headers["X-Timestamp"], req.headers["X-Signature"], req.content)
    env = json.loads(req.content)
    assert env["type"] == "user.disabled" and env["data"] == {"uid": "zhangsan"} and env["event_id"].startswith("evt_")
    assert conn.execute("SELECT status FROM event_outbox").fetchone()["status"] == "sent"


def test_retry_keeps_event_id_and_recovers(conn, settings, advance):
    make_event(conn)
    rcv = Receiver(["down", 503, 202])
    run(conn, settings, rcv)
    row = conn.execute("SELECT * FROM event_outbox").fetchone()
    assert row["status"] == "pending" and row["attempts"] == 1
    assert run(conn, settings, rcv) == 0  # backoff not elapsed
    advance(2)
    run(conn, settings, rcv)
    advance(10)
    run(conn, settings, rcv)
    assert conn.execute("SELECT status FROM event_outbox").fetchone()["status"] == "sent"
    assert len({json.loads(c.content)["event_id"] for c in rcv.calls}) == 1 and len(rcv.calls) == 3


def test_429_is_retried_but_4xx_is_dead_and_resendable(conn, settings):
    make_event(conn)
    run(conn, settings, Receiver([429]))
    assert conn.execute("SELECT status FROM event_outbox").fetchone()["status"] == "pending"
    conn.execute("UPDATE event_outbox SET next_attempt_at=0")
    run(conn, settings, Receiver([422]))
    row = conn.execute("SELECT * FROM event_outbox").fetchone()
    assert row["status"] == "dead" and "422" in row["last_error"]
    assert outbox.resend_dead(conn, row["event_id"])
    run(conn, settings, Receiver([202]))
    assert conn.execute("SELECT status FROM event_outbox").fetchone()["status"] == "sent"


def test_dead_after_max_attempts(conn, settings):
    make_event(conn)
    for _ in range(outbox.MAX_ATTEMPTS):
        conn.execute("UPDATE event_outbox SET next_attempt_at=0 WHERE status='pending'")
        run(conn, settings, Receiver(["down"]))
    assert conn.execute("SELECT status FROM event_outbox").fetchone()["status"] == "dead"


def test_approval_event_payload_has_ids_only(client, auth, conn):
    r = client.post("/api/approvals", headers=auth("wangwu"), json={"type": "purchase", "title": "机密标题", "amount": 1})
    data = json.loads(conn.execute("SELECT data_json FROM event_outbox WHERE type='approval.created'").fetchone()[0])
    assert data == {"approval_id": r.json()["id"], "version": 1, "approver_uid": "lisi", "applicant_uid": "wangwu"}
