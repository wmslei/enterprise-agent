"""Agent-side MCP host tests (docs/07 §5).

A fake MCP server (httpx.MockTransport) stands in for the control plane.
Covers: the triple-header handshake, the mcp__hub__ prefix seen by the model,
prefix stripping + _meta.context on tools/call, untrusted wrapping of tool
results, and the deterministic authorization_lost / mcp_unavailable failure
paths (never fed back to the model).
"""

import json

import httpx
import pytest

from agent_core import db
from agent_core.config import Settings
from agent_core.core import Agent
from agent_core.llm.mock import MockLLM, call, text
from agent_core.mcp.config import tool_model_name
from common.models import AgentMessageIn

pytestmark = pytest.mark.anyio

MCP_URL = "http://hub.test/mcp"
MCP_TOKEN = "test-mcp-token"
HUB_TOOL = tool_model_name("hub", "search_docs")  # mcp__hub__search_docs


class FakeMCP:
    """Minimal JSON-RPC responder mirroring the control plane's v1 server."""

    def __init__(self, *, auth_lost_at: str | None = None, auth_required_at: str | None = None,
                 http_status: int = 200):
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict] = []
        self.auth_lost_at = auth_lost_at  # "tools/list" | "tools/call" | None
        self.auth_required_at = auth_required_at  # "tools/call" | None (docs/10 §7)
        self.http_status = http_status
        self.tool = {"name": "search_docs", "description": "检索文档",
                     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}}}
        self.call_out = {"ok": True, "results": [{"doc_id": "d1", "title": "采购制度"}]}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content) if request.content else {}
        self.bodies.append(body)
        method = body.get("method")
        if request.url.path != "/mcp":  # emitter webhooks etc.
            return httpx.Response(200, json={"ok": True})
        if self.http_status >= 400:
            return httpx.Response(self.http_status, json={"error": "boom"})
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "0"}}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            if self.auth_lost_at == "tools/list":
                return self._err(body["id"], "authorization_lost")
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"tools": [self.tool]}})
        if method == "tools/call":
            if self.auth_lost_at == "tools/call":
                return self._err(body["id"], "authorization_lost")
            if self.auth_required_at == "tools/call":
                return self._err(body["id"], "authorization_required", data={
                    "system": "hr", "bind_url": "http://hub.test/oauth/bind?ticket=t1"})
            out = {"content": [{"type": "text",
                                "text": json.dumps(self.call_out, ensure_ascii=False)}], "isError": False}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": out})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "error": {
            "code": -32601, "message": "method not found"}})

    @staticmethod
    def _err(rid, code, data=None):
        rpc_code = {"authorization_lost": -32001, "authorization_required": -32002}.get(code, -32601)
        err = {"code": rpc_code, "message": code}
        if data:
            err["data"] = data
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "error": err})

    def methods(self):
        return [b.get("method") for b in self.bodies]


async def make_agent(settings, llm, fake):
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    return await Agent.create(settings, llm=llm, http=http)


def msg(text_, key, context=None):
    return AgentMessageIn(text=text_, idempotency_key=key, context=context)


async def run_once(agent, context=None):
    status, body = await agent.runs.submit("s_mcp", msg("查一下采购制度", "k1", context=context))
    assert status == 202
    await agent.runs.drain()
    return await db.fetchone(agent.conn, "SELECT status, error FROM runs WHERE run_id=?", (body["run_id"],))


async def events_of(agent, run_id):
    rows = await db.fetchall(agent.conn,
                             "SELECT type, payload_json FROM run_events WHERE run_id=? ORDER BY seq", (run_id,))
    return [(r["type"], json.loads(r["payload_json"])) for r in rows]


@pytest.fixture
def mcp_settings(settings, tmp_path):
    # the tool plane is fully driven by the JSON registry (docs/07 §5.1):
    # point the agent at a temp file carrying the fake hub's endpoint + token
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"servers": [
        {"name": "hub", "auth": "session", "url": MCP_URL, "token": MCP_TOKEN}]}), encoding="utf-8")
    settings.mcp_servers_config = str(cfg)
    return settings


# --- happy path ---------------------------------------------------------------------

async def test_run_handshakes_prefixes_and_strips(mcp_settings):
    fake = FakeMCP()
    seen = {}

    def first(messages, tools):
        seen["specs"] = [t.name for t in tools]
        return call(HUB_TOOL, query="采购")

    llm = MockLLM(script=[first, text("完成")])
    agent = await make_agent(mcp_settings, llm, fake)
    try:
        run = await run_once(agent, context={"conversation_id": "c1"})
        assert run["status"] == "succeeded" and run["error"] is None

        # the model saw the prefixed remote tool next to the builtin one
        assert HUB_TOOL in seen["specs"] and "get_current_time" in seen["specs"]

        # handshake: initialize -> notifications/initialized -> tools/list -> tools/call
        assert fake.methods()[:4] == ["initialize", "notifications/initialized", "tools/list", "tools/call"]
        init, call_body = fake.bodies[0], fake.bodies[3]
        assert init["params"]["clientInfo"]["name"] == "agent-core"
        assert call_body["params"]["name"] == "search_docs"  # prefix stripped on the wire
        assert call_body["params"]["_meta"]["context"] == {"conversation_id": "c1",
                                                           "tenant_id": "default"}

        # every /mcp request carried the triple (docs/07 §5.1)
        for r in fake.requests:
            if r.url.path == "/mcp":
                assert r.headers["Authorization"] == f"Bearer {MCP_TOKEN}"
                assert r.headers["X-Session-Id"] == "s_mcp"
                assert r.headers["X-Run-Id"]
    finally:
        await agent.stop()


async def test_tool_result_is_wrapped_as_untrusted(mcp_settings):
    fake = FakeMCP()
    llm = MockLLM(script=[call(HUB_TOOL, query="采购"), text("完成")])
    agent = await make_agent(mcp_settings, llm, fake)
    try:
        await run_once(agent)
        tool_msgs = [m for m in llm.calls[1][0] if m["role"] == "tool"]
        assert len(tool_msgs) == 1
        content = tool_msgs[0]["content"]
        assert content.startswith(f"<<DATA nonce=") and f"source=tool.{HUB_TOOL}" in content.splitlines()[0]
        assert "采购制度" in content
    finally:
        await agent.stop()


# --- deterministic failure paths -------------------------------------------------------

async def test_auth_lost_at_tools_list_fails_run_without_model(mcp_settings):
    fake = FakeMCP(auth_lost_at="tools/list")
    llm = MockLLM(script=[text("不该被调用")])
    agent = await make_agent(mcp_settings, llm, fake)
    try:
        status, body = await agent.runs.submit("s_mcp", msg("查一下采购制度", "k1"))
        await agent.runs.drain()
        run = await db.fetchone(agent.conn, "SELECT status, error FROM runs WHERE run_id=?", (body["run_id"],))
        assert run["status"] == "failed" and run["error"] == "authorization_lost"
        assert llm.calls == []  # the error is never fed to the model
        # docs/05 §5.4 / docs/07 §5.2: auth lost during the handshake fails the run
        # with run.authorization_lost(stage=tools_list) and NO preceding run.started.
        evs = [t for t, _ in await events_of(agent, body["run_id"])]
        assert evs == ["run.queued", "run.authorization_lost"]
        lost = dict(await events_of(agent, body["run_id"]))["run.authorization_lost"]
        assert lost["stage"] == "tools_list"
    finally:
        await agent.stop()


async def test_auth_lost_mid_loop_fails_run(mcp_settings):
    fake = FakeMCP(auth_lost_at="tools/call")
    llm = MockLLM(script=[call(HUB_TOOL, query="采购"), text("不该发生")])
    agent = await make_agent(mcp_settings, llm, fake)
    try:
        status, body = await agent.runs.submit("s_mcp", msg("查", "k1"))
        await agent.runs.drain()
        run = await db.fetchone(agent.conn, "SELECT status, error FROM runs WHERE run_id=?", (body["run_id"],))
        assert run["status"] == "failed" and run["error"] == "authorization_lost"
        assert len(llm.calls) == 1  # second turn never happened
        ev_list = await events_of(agent, body["run_id"])
        evs = dict(ev_list)
        # handshake succeeded, so run.started is present; the failure is the
        # dedicated run.authorization_lost(stage=tool_call), not run.failed.
        assert [t for t, _ in ev_list] == ["run.queued", "run.started", "run.authorization_lost"]
        assert evs["run.authorization_lost"]["stage"] == "tool_call"
    finally:
        await agent.stop()


async def test_auth_required_mid_loop_emits_run_authorization_required(mcp_settings):
    # docs/10 §7: the tool's system was never bound -> -32002 ends the run with
    # run.authorization_required(system=...); the hub turns it into a bind link.
    fake = FakeMCP(auth_required_at="tools/call")
    llm = MockLLM(script=[call(HUB_TOOL, query="张三"), text("不该发生")])
    agent = await make_agent(mcp_settings, llm, fake)
    try:
        status, body = await agent.runs.submit("s_mcp", msg("查一下张三", "k1"))
        await agent.runs.drain()
        run = await db.fetchone(agent.conn, "SELECT status, error FROM runs WHERE run_id=?", (body["run_id"],))
        assert run["status"] == "failed" and run["error"] == "authorization_required"
        assert len(llm.calls) == 1  # second turn never happened
        ev_list = await events_of(agent, body["run_id"])
        evs = dict(ev_list)
        assert [t for t, _ in ev_list] == ["run.queued", "run.started", "run.authorization_required"]
        assert evs["run.authorization_required"]["panel_data"]["system"] == "hr"
    finally:
        await agent.stop()


async def test_mcp_transport_failure_is_mcp_unavailable(mcp_settings):
    fake = FakeMCP(http_status=503)
    llm = MockLLM(script=[text("不该被调用")])
    agent = await make_agent(mcp_settings, llm, fake)
    try:
        run = await run_once(agent)
        assert run["status"] == "failed" and run["error"] == "mcp_unavailable"
        assert llm.calls == []
    finally:
        await agent.stop()


async def test_empty_registry_path_disables_the_plane(settings):
    # the default conftest settings have mcp_servers_config="" — runs work with builtins only
    fake = FakeMCP()
    llm = MockLLM(script=[text("你好")])
    agent = await make_agent(settings, llm, fake)
    try:
        run = await run_once(agent)
        assert run["status"] == "succeeded"
        assert fake.bodies == []  # no handshake at all
    finally:
        await agent.stop()