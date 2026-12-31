"""Fixtures for control-plane (panel) tests — post docs/13 split.

The panel is a pure business layer: mock_internal runs behind an ASGI
transport, gateway-back's REST surface (docs/13 §5.5) and the agent command
plane are faked. User-facing messages are observed on FakeBack; action clicks
are injected by POSTing signed Envelopes to /webhooks/back (docs/13 §5.6).
"""

import json
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from common import signing
from common.models import Envelope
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


class FakeBack:
    """Stands in for gateway-back's REST surface (docs/13 §5.5)."""

    def __init__(self, key: str):
        self.key = key
        self.messages: dict[str, dict] = {}  # msg_id -> {ref, payload, current, seq}
        self.by_ref: dict[str, str] = {}
        self.updates: list[tuple[str, dict]] = []   # POST /messages/update: (msg_id, body)
        self.requests: list[tuple[str, str]] = []
        self.send_status: int | None = None  # force an error status for POST /messages
        self.no_binding: set[str] = set()
        self.confirm_status = 200
        self.ensure_status = 200
        self.confirm_calls: list[dict] = []
        self.ensure_calls: list[dict] = []
        self.lifecycle_calls: list[dict] = []
        self.identity_statuses: dict[str, str] = {}  # agent_user_id -> status (default "active")
        self._uid_seq = 0
        self._emp_users: dict[str, str] = {}  # emp_no -> agent_user_id (back merges by emp_no)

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
        if request.method == "POST" and path == "/messages/update":
            self.updates.append((body["msg_id"], body))
            return httpx.Response(200, json={"ok": True})
        if path == "/bindings/confirm":
            self.confirm_calls.append(body)
            if self.confirm_status == 200:
                return httpx.Response(200, json={"bound": True, "agent_user_id": body.get("agent_user_id")})
            return httpx.Response(self.confirm_status, json={"error": {"code": "conflict"}})
        if path == "/bindings/ensure":
            self.ensure_calls.append(body)
            if self.ensure_status != 200:
                return httpx.Response(self.ensure_status, json={"error": {"code": "internal_error"}})
            emp_no = body.get("emp_no") or ""
            if emp_no not in self._emp_users:
                self._uid_seq += 1
                self._emp_users[emp_no] = f"u_back_{self._uid_seq}"
            return httpx.Response(200, json={
                "agent_user_id": self._emp_users[emp_no],
                "display_name": (body.get("display") or {}).get("name", ""),
            })
        if path == "/lifecycle/status":
            self.lifecycle_calls.append(body)
            return httpx.Response(200, json={"ok": True})
        if request.method == "GET" and path == "/identity/status":
            uid = request.url.params.get("agent_user_id", "")
            return httpx.Response(200, json={"status": self.identity_statuses.get(uid, "active")})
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
    """Stands in for the agent command plane: only the job callback relay edge
    (docs/12 §7.6) reaches it from the panel."""

    def __init__(self, key: str):
        self.key = key
        self.job_callbacks: list[tuple[str, dict, dict]] = []  # (server, headers, body)
        self.job_callback_status = 200
        self.job_callback_body: dict | None = None  # default {"ok": True}

    async def handler(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        if request.method == "POST" and len(parts) == 3 and parts[0] == "webhook" and parts[1] == "jobs":
            self.job_callbacks.append((parts[2], dict(request.headers), json.loads(request.content or b"{}")))
            body = self.job_callback_body if self.job_callback_body is not None else {"ok": True}
            return httpx.Response(self.job_callback_status, json=body)
        if request.headers.get("Authorization") != f"Bearer {self.key}":
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})
        return httpx.Response(404, json={})


class HybridTransport(httpx.AsyncBaseTransport):
    """Hub outbound traffic: internal URLs hit the mock_internal ASGI app,
    gateway-back URLs the fake."""

    def __init__(self, mock_app, fake_back: FakeBack):
        self._asgi = httpx.ASGITransport(app=mock_app)
        self._back = fake_back

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "internal":
            return await self._asgi.handle_async_request(request)
        return self._back.handler(request)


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
def fake_back(hub_settings):
    return FakeBack(hub_settings.k_panel_to_back)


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
                    agent_api_url="http://agent", back_api_url="http://back",
                    systems=systems, default_bind_system="oa",
                    jobs_webhook_secrets={"hub": JOB_WEBHOOK_SECRET},
                    background=False)


@pytest.fixture
def fake_agent(hub_settings):
    return FakeAgent(hub_settings.k_to_agent)


@pytest.fixture
async def hub(hub_settings, mock_app, fake_back, fake_agent):
    http = httpx.AsyncClient(transport=HybridTransport(mock_app, fake_back))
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
def env(hub, hub_client, fake_back, fake_agent, mock_app, mock_settings, mi_conn):
    e = Env()
    e.hub, e.client, e.conn, e.agent = hub, hub_client, fake_back, fake_agent
    e.mock_app, e.mock_settings, e.mi = mock_app, mock_settings, mi_conn
    e.users = {}
    # session_id -> agent_user_id registry standing in for the X-Agent-User-Id
    # header agent_core sends on tool-plane requests (docs/13 §5.4)
    e.sessions: dict[str, str] = {}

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
        if source == "back":
            secret = key or hub.s.k_back_to_panel
            path = "/webhooks/back"
            env_model = Envelope(event_id=event_id or f"evt_{time.time_ns()}", type=type_,
                                 ts=datetime.now(timezone.utc), data=data)
            body = env_model.model_dump_json().encode()
        else:
            secret = key or hub.s.systems[source].webhook_secret
            path = f"/webhooks/systems/{source}"
            body = json.dumps({
                "event_id": event_id or f"evt_{time.time_ns()}", "type": type_,
                "ts": datetime.now(timezone.utc).isoformat(), "data": data}).encode()
        return await hub_client.post(path, content=body,
                                     headers={"Content-Type": "application/json",
                                              **signing.make_headers(secret, body)})

    async def click(uid: str, token: str, action: str, as_uid: str | None = None):
        """An action click as gateway-back would forward it (docs/13 §5.6)."""
        return await webhook("back", "action.invoked", {
            "agent_user_id": e.users[as_uid or uid], "action_token": token, "action_id": action,
            "context": {"conversation_id": f"c_{uid}", "message_ref": "mr_x", "scope": "direct",
                        "channel_metadata": {}}})

    async def settle():
        await hub.inbox.drain()

    async def mi_exec(sql: str, *params):
        await mi_db.run(mi_conn, sql, *params)

    def tokens_of(uid: str) -> list[str]:
        """Card tokens sent to the user, newest last."""
        return [m["payload"]["message"]["action_token"] for m in fake_back.cards(e.users[uid])]

    e.bind, e.webhook, e.click, e.settle, e.mi_exec, e.tokens_of = (
        bind, webhook, click, settle, mi_exec, tokens_of)
    return e