"""front -> back outbox: signing, retry/backoff, dead letters, per-route FIFO."""

import json

import httpx
import pytest

from common import signing
from gateway import db

from tests.gateway.conftest import FakeAdapter, K_FRONT_TO_BACK

pytestmark = pytest.mark.anyio


class FakeBack:
    """httpx MockTransport standing in for the gateway-back webhook endpoint."""

    def __init__(self, status: int = 200):
        self.status = status
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json={"ok": True})


def _inject(hub, fake) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    hub.back_outbox.http = client
    return client


async def test_enqueue_and_deliver_signed(hub, conn):
    fake = FakeBack()
    client = _inject(hub, fake)
    try:
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {"hello": "world"})
        assert await hub.back_outbox.process_due() == 1

        assert len(fake.requests) == 1
        req = fake.requests[0]
        assert req.url.path == "/webhooks/front"
        assert signing.verify(K_FRONT_TO_BACK, req.headers.get("X-Timestamp"),
                              req.headers.get("X-Signature"), req.content)
        env = json.loads(req.content)
        assert env["type"] == "inbound.message"
        assert env["data"] == {"hello": "world"}
        assert env["event_id"].startswith("evt_")

        row = await db.fetchone(conn, "SELECT status FROM hub_outbox")
        assert row["status"] == "sent"
    finally:
        await client.aclose()


async def test_bad_signature_rejected_by_receiver(hub, conn):
    """Sanity: the envelope we sign verifies with our key and not another's."""
    fake = FakeBack()
    client = _inject(hub, fake)
    try:
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {})
        await hub.back_outbox.process_due()
        req = fake.requests[0]
        assert signing.verify(K_FRONT_TO_BACK, req.headers["X-Timestamp"], req.headers["X-Signature"], req.content)
        assert not signing.verify("wrong-key", req.headers["X-Timestamp"], req.headers["X-Signature"], req.content)
    finally:
        await client.aclose()


async def test_retry_on_500_with_backoff(hub, conn):
    import time
    fake = FakeBack(status=500)
    client = _inject(hub, fake)
    try:
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {})
        await hub.back_outbox.process_due()
        row = await db.fetchone(conn, "SELECT * FROM hub_outbox")
        assert row["status"] == "pending"
        assert row["attempts"] == 1
        assert row["last_error"] == "http_500"
        assert row["next_attempt_at"] > time.time()  # backed off

        # Not yet due -> no further attempt
        await hub.back_outbox.process_due()
        assert len(fake.requests) == 1
    finally:
        await client.aclose()


async def test_client_4xx_goes_dead(hub, conn):
    fake = FakeBack(status=400)
    client = _inject(hub, fake)
    try:
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {})
        await hub.back_outbox.process_due()
        row = await db.fetchone(conn, "SELECT * FROM hub_outbox")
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
    hub.back_outbox.http = client
    try:
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {})
        for _ in range(8):
            await db.run(conn, "UPDATE hub_outbox SET next_attempt_at=0")
            await hub.back_outbox.process_due()
        row = await db.fetchone(conn, "SELECT * FROM hub_outbox")
        assert row["status"] == "dead"
        assert row["attempts"] == 8
        assert calls["n"] == 8
    finally:
        await client.aclose()


async def test_dead_letter_notice_via_adapter(hub, conn):
    """A dead event triggers one throttled plain-text apology through the adapter."""
    fake = FakeBack(status=400)
    client = _inject(hub, fake)
    adapter = FakeAdapter("simple_chat")
    hub.register(adapter)
    try:
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {})
        await hub.back_outbox.process_due()
        assert adapter.texts() == ["服务暂时不可用，请稍后再试。"]
        # second dead event on the same route within the window: no second notice
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {})
        await hub.back_outbox.process_due()
        assert len(adapter.texts()) == 1
    finally:
        await client.aclose()


async def test_per_route_head_of_line_blocking(hub, conn):
    fake = FakeBack(status=500)
    client = _inject(hub, fake)
    try:
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {"n": 1})
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {"n": 2})
        await hub.back_outbox.process_due()
        rows = await db.fetchall(conn, "SELECT * FROM hub_outbox ORDER BY seq")
        assert rows[0]["attempts"] == 1  # head tried and backed off
        assert rows[1]["attempts"] == 0  # tail untouched: strict per-route order
        assert len(fake.requests) == 1
    finally:
        await client.aclose()


async def test_cross_route_independence(hub, conn):
    class Mixed:
        def __init__(self):
            self.requests = []

        def handler(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            body = json.loads(request.content)
            # fail everything for alice's route, succeed for bob's
            if body["data"].get("user") == "au_1":
                return httpx.Response(500)
            return httpx.Response(200)

    fake = Mixed()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    hub.back_outbox.http = client
    try:
        await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {"user": "au_1"})
        await hub.back_outbox.enqueue("simple_chat:bob", "inbound.message", {"user": "au_2"})
        await hub.back_outbox.process_due()
        rows = {r["route_key"]: r for r in await db.fetchall(conn, "SELECT * FROM hub_outbox")}
        assert rows["simple_chat:alice"]["status"] == "pending"   # backing off, not dead
        assert rows["simple_chat:bob"]["status"] == "sent"        # unaffected
    finally:
        await client.aclose()


async def test_event_id_unique_per_enqueue(hub, conn):
    await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {})
    await hub.back_outbox.enqueue("simple_chat:alice", "inbound.message", {})
    rows = await db.fetchall(conn, "SELECT event_id FROM hub_outbox")
    assert len({r["event_id"] for r in rows}) == 2


async def test_binding_status(hub, conn):
    class Bound:
        def handler(self, request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/bindings/status"
            assert request.url.params["channel"] == "simple_chat"
            return httpx.Response(200, json={"bound": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(Bound().handler))
    hub.back_outbox.http = client
    try:
        assert await hub.back_outbox.binding_status("simple_chat", "alice") is True
    finally:
        await client.aclose()

    # transport error -> False (fail closed)
    def boom(request):
        raise httpx.ConnectError("down")

    client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    hub.back_outbox.http = client
    try:
        assert await hub.back_outbox.binding_status("simple_chat", "alice") is False
    finally:
        await client.aclose()