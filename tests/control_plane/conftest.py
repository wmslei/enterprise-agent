"""Fixtures for control-plane (business layer) tests.

The hub is exercised in isolation: mock_internal runs behind an ASGI transport,
the gateway module's ops API and the agent command plane are faked. Agent
events are injected by POSTing signed envelopes to /webhooks/agent.
"""

import asyncio
import json
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from common import signing
from control_plane import db
from control_plane.app import create_app
from control_plane.config import Settings, SystemConfig
from control_plane.hub import Hub
from mock_internal import db as mi_db
from mock_internal.app import create_app as create_mock_app
from mock_internal.auth.tokens import SCOPES as MI_SCOPES
from mock_internal.config import (SYSTEM_CLIENT_IDS, SYSTEM_CLIENT_SECRETS, SYSTEM_WEBHOOK_SECRETS,
                                  SYSTEMS, Settings as MockSettings)
from mock_internal.seed import seed
from tests.mock_internal.conftest import authorize_code

# Per-server secret for the job callback relay edge (docs/12 §7.6); mirrored in
# the hub_settings fixture.
JOB_WEBHOOK_SECRET = "test-hub-webhook-secret"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeGateway:
    """Stands in for the gateway module's operation API (contract C3)."""

    def __init__(self, key: str):
        self.key = key
        self.messages: dict[str, dict] = {}  # msg_id -> {ref, payload, current}
        self.by_ref: dict[str, str] = {}
        self.updates: list[tuple[str, dict]] = []
        self.requests: list[tuple[str, str]] = []
        self.send_status: int | None = None  # force an error status for POST /messages
        self.no_binding: set[str] = set()
        self.confirm_status = 200
        self.confirm_calls: list[dict] = []
        self.unbind_calls: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        ok = signing.verify(self.key, request.headers.get("X-Timestamp"), request.headers.get("X-Signature"),
                            request.content)
        if not ok:
            return httpx.Response(401, json={"error": {"code": "invalid_signature", "message": "", "details": {}}})
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        self.requests.append((request.method, path))
        if request.method == "POST" and path == "/messages":
            if self.send_status:
                return httpx.Response(self.send_status, json={"error": {"code": "internal_error"}})
            if body["msg_id"] in self.messages:
                m = self.messages[body["msg_id"]]
                return httpx.Response(200, json=self._resp(body["msg_id"], m["ref"]))
            if body["to"] in self.no_binding:
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "",
                                                           "details": {"reason": "no_binding"}}})
            ref = f"mr_{len(self.messages) + 1}"
            self.messages[body["msg_id"]] = {"ref": ref, "payload": body, "current": body["message"], "seq": 1}
            self.by_ref[ref] = body["msg_id"]
            return httpx.Response(200, json=self._resp(body["msg_id"], ref))
        if request.method == "PUT" and path.startswith("/messages/"):
            ref = path.rsplit("/", 1)[1]
            m = self.messages[self.by_ref[ref]]
            self.updates.append((ref, body))
            applied = body["seq"] > m["seq"]
            if applied:
                m["seq"] = body["seq"]
                m["current"] = body["message"]
            return httpx.Response(200, json={"applied": applied})
        if path == "/bindings/confirm":
            self.confirm_calls.append(body)
            if self.confirm_status == 200:
                return httpx.Response(200, json={"bound": True})
            return httpx.Response(self.confirm_status, json={"error": {"code": "conflict"}})
        if path == "/bindings/unbind":
            self.unbind_calls.append(body)
            return httpx.Response(200, json={"unbound": True})
        return httpx.Response(404, json={})

    @staticmethod
    def _resp(msg_id, ref):
        return {"msg_id": msg_id, "message_ref": ref, "status": "delivered",
                "deliveries": [{"channel": "fake", "status": "delivered", "error": None}]}

    def to(self, uid: str) -> list[dict]:
        return [m for m in self.messages.values() if m["payload"]["to"] == uid]

    def texts(self, uid: str) -> list[str]:
        return [m["current"].get("text", "") for m in self.to(uid) if m["current"]["type"] in ("text", "action_result")]

    def cards(self, uid: str) -> list[dict]:
        return [m for m in self.to(uid) if m["payload"]["message"]["type"] == "confirm_request"]


class FakeAgent:
    """Stands in for the agent command plane (docs/07 §3): records calls, no runs."""

    def __init__(self, key: str):
        self.key = key
        self.messages: list[tuple[str, dict]] = []  # (session_id, body)
        self.deleted: list[str] = []
        self.delete_status = 200
        self.post_status = 202
        self.gate: asyncio.Event | None = None  # set to block POSTs (tests that need a slow agent)
        # Reconciliation support (docs/05 §5.5): session -> last_run, run -> events/run info.
        self.last_runs: dict[str, dict | None] = {}   # session_id -> {"run_id","status"} | None
        self.run_events: dict[str, list[dict]] = {}   # run_id -> replay event dicts
        self.runs: dict[str, dict] = {}               # run_id -> GET /runs/{id} body
        # Job callback relay (docs/12 §7.6): POST /webhook/jobs/{server} arrives
        # without a Bearer token (X-Webhook-Secret auth); record (server, headers, body).
        self.job_callbacks: list[tuple[str, dict, dict]] = []
        self.job_callback_status = 200
        self.job_callback_body: dict | None = None    # default {"ok": True}

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if self.gate is not None and request.method == "POST":
            await self.gate.wait()
        parts = request.url.path.strip("/").split("/")
        # Relay-forwarded job callbacks: X-Webhook-Secret auth, no Bearer (docs/12 §7.6).
        if request.method == "POST" and len(parts) == 3 and parts[0] == "webhook" and parts[1] == "jobs":
            self.job_callbacks.append((parts[2], dict(request.headers), json.loads(request.content or b"{}")))
            body = self.job_callback_body if self.job_callback_body is not None else {"ok": True}
            return httpx.Response(self.job_callback_status, json=body)
        if request.headers.get("Authorization") != f"Bearer {self.key}":
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})
        if request.method == "POST" and len(parts) == 3 and parts[2] == "messages":
            self.messages.append((parts[1], json.loads(request.content)))
            return httpx.Response(self.post_status, json={"run_id": f"run_{len(self.messages)}"})
        if request.method == "DELETE" and len(parts) == 2:
            self.deleted.append(parts[1])
            return httpx.Response(self.delete_status, json={})
        if request.method == "GET":
            if parts[0] == "sessions" and len(parts) == 2:
                return httpx.Response(200, json={"session_id": parts[1],
                                                 "last_run": self.last_runs.get(parts[1])})
            if parts[0] == "runs" and len(parts) == 2:
                if parts[1] in self.runs:
                    return httpx.Response(200, json=self.runs[parts[1]])
                return httpx.Response(404, json={})
            if parts[0] == "runs" and len(parts) == 3 and parts[2] == "events":
                after_seq = int(request.url.params.get("after_seq", "0"))
                events = [e for e in self.run_events.get(parts[1], []) if e["seq"] > after_seq]
                return httpx.Response(200, json={"events": events})
        return httpx.Response(404, json={})


class HybridTransport(httpx.AsyncBaseTransport):
    """Hub outbound traffic: internal URLs hit the mock_internal ASGI app, gateway URLs the fake."""

    def __init__(self, mock_app, fake_gateway: FakeGateway):
        self._asgi = httpx.ASGITransport(app=mock_app)
        self._conn = fake_gateway

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "internal":
            return await self._asgi.handle_async_request(request)
        return self._conn.handler(request)


class Env:
    pass


@pytest.fixture
def advance(monkeypatch):
    offset = {"v": 0.0}
    monkeypatch.setattr("common.clock.now", lambda: time.time() + offset["v"])

    def _advance(seconds: float) -> None:
        offset["v"] += seconds

    return _advance


@pytest.fixture
async def mock_settings(tmp_path):
    s = MockSettings(db_path=str(tmp_path / "mi.db"), worker_enabled=False)
    await seed(s)
    return s


@pytest.fixture
async def mock_app(mock_settings):
    return create_mock_app(mock_settings)


@pytest.fixture
async def mi_conn(mock_settings):
    c = await mi_db.connect(mock_settings.db_path)
    yield c
    await c.close()


@pytest.fixture
def fake_gateway(hub_settings):
    return FakeGateway(hub_settings.k_hub_to_gateway)


@pytest.fixture
async def hub_settings(tmp_path):
    # hub_public_url stays at its default: mock_internal seeds its OAuth client
    # with that same redirect URI, and the code exchange validates it.
    # default_bind_system stays "oa" here: these tests are OA-centric; the hr
    # default is covered by dedicated tests.
    systems = {key: SystemConfig(
        key=key, display_name=f"{key.upper()} 系统", api_url=f"http://internal/{key}",
        client_id=SYSTEM_CLIENT_IDS[key], client_secret=SYSTEM_CLIENT_SECRETS[key],
        webhook_secret=SYSTEM_WEBHOOK_SECRETS[key], scopes=" ".join(MI_SCOPES[key]),
    ) for key in SYSTEMS}
    return Settings(db_path=str(tmp_path / "hub.db"),
                    agent_api_url="http://agent", gateway_api_url="http://gateway",
                    systems=systems, default_bind_system="oa",
                    jobs_webhook_secrets={"hub": JOB_WEBHOOK_SECRET},
                    background=False)


@pytest.fixture
def fake_agent(hub_settings):
    return FakeAgent(hub_settings.k_to_agent)


@pytest.fixture
async def hub(hub_settings, mock_app, fake_gateway, fake_agent):
    http = httpx.AsyncClient(transport=HybridTransport(mock_app, fake_gateway))
    agent_http = httpx.AsyncClient(transport=httpx.MockTransport(fake_agent.handler))
    h = await Hub.create(hub_settings, http=http, agent_http=agent_http)
    await h.start()
    yield h
    await h.stop()
    await http.aclose()
    await agent_http.aclose()


@pytest.fixture
async def hub_client(hub):
    # ASGITransport does not run lifespan; the hub fixture already started it.
    app = create_app(hub=hub)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub") as c:
        c.app = app
        yield c


@pytest.fixture
def env(hub, hub_client, fake_gateway, fake_agent, mock_app, mock_settings, mi_conn):
    e = Env()
    e.hub, e.client, e.conn, e.agent = hub, hub_client, fake_gateway, fake_agent
    e.mock_app, e.mock_settings, e.mi = mock_app, mock_settings, mi_conn
    e.users = {}

    async def bind(uid: str, state: str | None = None, between=None, system: str = "oa"):
        """Full browser bind flow. Returns the final callback response."""
        browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=hub_client.app), base_url="http://hub")
        async with browser:
            r = await browser.get("/oauth/bind", params={"state": state or f"bs_{uid}", "system": system})
            assert r.status_code == 302, r.text
            q = parse_qs(urlparse(r.headers["location"]).query)
            _, code = await authorize_code(mock_app, mock_settings, uid, state=q["state"][0], system=system)
            if between:
                await between()
            r = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
        if r.status_code == 200:
            e.users[uid] = await hub.identity.by_external_uid(system, uid)
        return r

    async def webhook(source: str, type_: str, data: dict, event_id: str | None = None, key: str | None = None):
        if source == "gateway":
            secret = key or hub.s.k_gateway_to_hub
            path = "/webhooks/gateway"
        else:
            secret = key or hub.s.systems[source].webhook_secret
            path = f"/webhooks/systems/{source}"
        body = json.dumps({
            "event_id": event_id or f"evt_{time.time_ns()}", "type": type_,
            "ts": datetime.now(timezone.utc).isoformat(), "data": data}).encode()
        return await hub_client.post(path, content=body,
                                     headers={"Content-Type": "application/json",
                                              **signing.make_headers(secret, body)})

    async def agent_event(type_: str, payload: dict, session_id: str, *, run_id: str = "run_1",
                          seq: int = 1, event_id: str | None = None):
        """Deliver one agent event the way the emitter would (docs/07 §6)."""
        body = json.dumps({
            "event_id": event_id or f"evt_{time.time_ns()}", "run_id": run_id, "session_id": session_id,
            "seq": seq, "type": type_, "payload": payload,
            "ts": datetime.now(timezone.utc).isoformat()}).encode()
        return await hub_client.post("/webhooks/agent", content=body,
                                     headers={"Content-Type": "application/json",
                                              **signing.make_headers(hub.s.k_agent_to_hub, body)})

    async def message(uid: str, text: str, mid: str | None = None):
        return await webhook("gateway", "message.received", {
            "agent_user_id": e.users[uid], "message_id": mid or f"m_{time.time_ns()}",
            "context": {"conversation_id": f"c_{uid}", "scope": "direct", "channel_metadata": {"k": "v"}},
            "content": text, "attachments": []})

    async def click(uid: str, token: str, action: str, as_uid: str | None = None):
        return await webhook("gateway", "action.invoked", {
            "agent_user_id": e.users[as_uid or uid], "action_token": token, "action_id": action,
            "context": {"conversation_id": f"c_{uid}", "message_ref": "mr_x", "scope": "direct",
                        "channel_metadata": {}}})

    async def settle():
        await hub.inbox.drain()
        await hub.outbox.process_due()

    async def mi_exec(sql: str, *params):
        await mi_db.run(mi_conn, sql, *params)

    def tokens_of(uid: str) -> list[str]:
        """Card tokens sent to the user, newest last."""
        return [m["payload"]["message"]["action_token"] for m in fake_gateway.cards(e.users[uid])]

    e.bind, e.webhook, e.agent_event, e.message, e.click, e.settle, e.mi_exec, e.tokens_of = (
        bind, webhook, agent_event, message, click, settle, mi_exec, tokens_of)
    return e
