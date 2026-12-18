"""core_outbox: signing, retry/backoff, dead letters, per-user FIFO ordering."""

import json

import httpx
import pytest

from common import signing
from connection import db

from tests.connection.conftest import K_CONN

pytestmark = pytest.mark.anyio


class FakeCore:
    """httpx MockTransport standing in for the core webhook endpoint."""

    def __init__(self, status: int = 200):
        self.status = status
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json={"ok": True})


def _inject(hub, fake: FakeCore) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    hub.core_outbox.http = client
    return client


async def test_enqueue_and_deliver_signed(hub, conn):
    fake = FakeCore()
    client = _inject(hub, fake)
    try:
        await hub.core_outbox.enqueue("au_1", "message.received", {"hello": "world"})
        assert await hub.core_outbox.process_due() == 1

        assert len(fake.requests) == 1
        req = fake.requests[0]
        assert req.url.path == "/webhooks/connection"
        assert signing.verify(K_CONN, req.headers.get("X-Timestamp"),
                              req.headers.get("X-Signature"), req.content)
        env = json.loads(req.content)
        assert env["type"] == "message.received"
        assert env["data"] == {"hello": "world"}
        assert env["ts"].endswith("Z")

        row = await db.fetchone(conn, "SELECT status FROM core_outbox")
        assert row["status"] == "sent"
    finally:
        await client.aclose()


async def test_bad_signature_rejected_by_receiver(hub, conn):
    """Sanity: the envelope we sign verifies with our key and not another's."""
    fake = FakeCore()
    client = _inject(hub, fake)
    try:
        await hub.core_outbox.enqueue("au_1", "message.received", {})
        await hub.core_outbox.process_due()
        req = fake.requests[0]
        assert signing.verify(K_CONN, req.headers["X-Timestamp"], req.headers["X-Signature"], req.content)
        assert not signing.verify("wrong-key", req.headers["X-Timestamp"], req.headers["X-Signature"], req.content)
    finally:
        await client.aclose()


async def test_retry_on_500_with_backoff(hub, conn):
    fake = FakeCore(status=500)
    client = _inject(hub, fake)
    try:
        await hub.core_outbox.enqueue("au_1", "message.received", {})
        await hub.core_outbox.process_due()
        row = await db.fetchone(conn, "SELECT * FROM core_outbox")
        assert row["status"] == "pending"
        assert row["attempts"] == 1
        assert row["last_error"] == "http_500"
        assert row["next_attempt_at"] > __import__("time").time()  # backed off

        # Not yet due -> no further attempt
        await hub.core_outbox.process_due()
        assert len(fake.requests) == 1
    finally:
        await client.aclose()


async def test_client_4xx_goes_dead(hub, conn):
    fake = FakeCore(status=400)
    client = _inject(hub, fake)
    try:
        await hub.core_outbox.enqueue("au_1", "message.received", {})
        await hub.core_outbox.process_due()
        row = await db.fetchone(conn, "SELECT * FROM core_outbox")
        assert row["status"] == "dead"
        assert row["attempts"] == 1
    finally:
        await client.aclose()


async def test_network_error_retries_then_dies(hub, conn):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("connection refused")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    hub.core_outbox.http = client
    try:
        await hub.core_outbox.enqueue("au_1", "message.received", {})
        for _ in range(8):
            await db.run(conn, "UPDATE core_outbox SET next_attempt_at=0")
            await hub.core_outbox.process_due()
        row = await db.fetchone(conn, "SELECT * FROM core_outbox")
        assert row["status"] == "dead"
        assert row["attempts"] == 8
        assert calls["n"] == 8
    finally:
        await client.aclose()


async def test_per_user_head_of_line_blocking(hub, conn):
    fake = FakeCore(status=500)
    client = _inject(hub, fake)
    try:
        await hub.core_outbox.enqueue("au_1", "message.received", {"n": 1})
        await hub.core_outbox.enqueue("au_1", "message.received", {"n": 2})
        await hub.core_outbox.process_due()
        rows = await db.fetchall(conn, "SELECT * FROM core_outbox ORDER BY seq")
        assert rows[0]["attempts"] == 1  # head tried and backed off
        assert rows[1]["attempts"] == 0  # tail untouched: strict per-user order
        assert len(fake.requests) == 1
    finally:
        await client.aclose()


async def test_cross_user_independence(hub, conn):
    class Mixed:
        def __init__(self):
            self.requests = []

        def handler(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            body = json.loads(request.content)
            # fail everything for au_1, succeed for au_2
            if body["data"].get("user") == "au_1":
                return httpx.Response(500)
            return httpx.Response(200)

    fake = Mixed()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    hub.core_outbox.http = client
    try:
        await hub.core_outbox.enqueue("au_1", "message.received", {"user": "au_1"})
        await hub.core_outbox.enqueue("au_2", "message.received", {"user": "au_2"})
        await hub.core_outbox.process_due()
        rows = {r["agent_user_id"]: r for r in await db.fetchall(conn, "SELECT * FROM core_outbox")}
        assert rows["au_1"]["status"] == "pending"   # backing off, not dead
        assert rows["au_2"]["status"] == "sent"      # unaffected by au_1's failure
    finally:
        await client.aclose()


async def test_event_id_unique_per_enqueue(hub, conn):
    await hub.core_outbox.enqueue("au_1", "message.received", {})
    await hub.core_outbox.enqueue("au_1", "message.received", {})
    rows = await db.fetchall(conn, "SELECT event_id FROM core_outbox")
    assert len({r["event_id"] for r in rows}) == 2