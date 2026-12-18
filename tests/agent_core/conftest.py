import json
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from agent_core import db as core_db
from agent_core.app import create_app as create_core_app
from agent_core.config import Settings
from agent_core.core import Core
from agent_core.llm.mock import MockLLM
from common import clock, signing
from mock_internal import db as mi_db
from mock_internal.app import create_app as create_mock_app
from mock_internal.config import Settings as MockSettings
from mock_internal.seed import seed
from tests.mock_internal.conftest import authorize_code


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeConnection:
    """Stands in for the connection module's operation API (contract C3)."""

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


class Env:
    pass


@pytest.fixture
def advance(monkeypatch):
    offset = {"v": 0.0}
    monkeypatch.setattr(clock, "now", lambda: time.time() + offset["v"])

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
def fake_conn():
    return FakeConnection(Settings().k_core_to_conn)


@pytest.fixture
def llm():
    return MockLLM()


@pytest.fixture
def core_settings(tmp_path):
    return Settings(db_path=str(tmp_path / "core.db"), internal_api_url="http://internal",
                    conn_api_url="http://conn", placeholder_delay=5.0, background=False)


@pytest.fixture
async def core(core_settings, mock_app, fake_conn, llm):
    internal_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=mock_app))
    conn_http = httpx.AsyncClient(transport=httpx.MockTransport(fake_conn.handler))
    c = await Core.create(core_settings, http=internal_http, conn_http=conn_http, llm=llm)
    await c.start()
    yield c
    await c.stop()
    await internal_http.aclose()
    await conn_http.aclose()


@pytest.fixture
async def core_client(core):
    app = create_core_app(core=core)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core") as c:
        c.app = app
        yield c


@pytest.fixture
def env(core, core_client, fake_conn, mock_app, mock_settings, mi_conn, llm):
    e = Env()
    e.core, e.client, e.conn, e.mock_app, e.mock_settings, e.mi, e.llm = (
        core, core_client, fake_conn, mock_app, mock_settings, mi_conn, llm)
    e.users = {}

    async def bind(uid: str, state: str | None = None, between=None):
        """Full browser bind flow. Returns the final callback response."""
        browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=core_client.app), base_url="http://core")
        async with browser:
            r = await browser.get("/oauth/bind", params={"state": state or f"bs_{uid}"})
            assert r.status_code == 302, r.text
            q = parse_qs(urlparse(r.headers["location"]).query)
            _, code = await authorize_code(mock_app, mock_settings, uid, state=q["state"][0])
            if between:
                await between()
            r = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
        if r.status_code == 200:
            e.users[uid] = await core.identity.by_external_uid(uid)
        return r

    async def webhook(source: str, type_: str, data: dict, event_id: str | None = None, key: str | None = None,
                      raw: bytes | None = None):
        secret = key or (core.s.k_conn_to_core if source == "connection" else core.s.k_internal_to_core)
        body = raw or json.dumps({
            "event_id": event_id or f"evt_{time.time_ns()}", "type": type_,
            "ts": datetime.now(timezone.utc).isoformat(), "data": data}).encode()
        return await core_client.post(f"/webhooks/{source}", content=body,
                                      headers={"Content-Type": "application/json",
                                               **signing.make_headers(secret, body)})

    async def message(uid: str, text: str, mid: str | None = None):
        a = e.users[uid]
        return await webhook("connection", "message.received", {
            "agent_user_id": a, "message_id": mid or f"m_{time.time_ns()}",
            "context": {"conversation_id": f"c_{uid}", "scope": "direct", "channel_metadata": {"k": "v"}},
            "content": text, "attachments": []})

    async def click(uid: str, token: str, action: str, as_uid: str | None = None):
        return await webhook("connection", "action.invoked", {
            "agent_user_id": e.users[as_uid or uid], "action_token": token, "action_id": action,
            "context": {"conversation_id": f"c_{uid}", "message_ref": "mr_x", "scope": "direct",
                        "channel_metadata": {}}})

    async def settle():
        await core.inbox.drain()
        await core.runs.drain()
        await core.outbox.process_due()

    async def mi_exec(sql: str, *params):
        await mi_db.run(mi_conn, sql, *params)

    def tokens_of(uid: str) -> list[str]:
        """Card tokens sent to the user, newest last."""
        return [m["payload"]["message"]["action_token"] for m in fake_conn.cards(e.users[uid])]

    e.bind, e.webhook, e.message, e.click, e.settle, e.mi_exec, e.tokens_of = (
        bind, webhook, message, click, settle, mi_exec, tokens_of)
    return e
