"""Tool-router tests (docs/07 §5, docs/05 §6.3).

Covers the multi-MCP plane: servers come from the JSON config (read fresh on
every load), model-facing names are mcp__<server>__<tool>, and each tool_call
routes back through the router to the owning server. Also covers config
degradation: url_setting resolution, disabled entries, missing files.
"""

import json

import httpx
import pytest

from agent_core import db
from agent_core.core import Agent
from agent_core.llm.mock import MockLLM, call, text
from agent_core.mcp.config import load_servers, tool_model_name
from common.models import AgentMessageIn

pytestmark = pytest.mark.anyio

# Two MCP servers served by one MockTransport, dispatched by host.
SERVERS = {"alpha.test": ("alpha", "alpha_tool"), "beta.test": ("beta", "beta_tool")}


def _multi_mcp_transport(records):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        records.append((request.url.host, body))
        if request.url.path != "/mcp":  # emitter webhooks etc.
            return httpx.Response(200, json={"ok": True})
        server, tool = SERVERS[request.url.host]
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                "serverInfo": {"name": server, "version": "0"}}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [
                {"name": tool, "description": f"{server} tool",
                 "inputSchema": {"type": "object", "properties": {}}}]}})
        if method == "tools/call":
            out = {"content": [{"type": "text",
                                "text": json.dumps({"server": server, "tool": body["params"]["name"]})}],
                   "isError": False}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": out})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "error": {
            "code": -32601, "message": "method not found"}})
    return httpx.MockTransport(handler)


def _write_config(tmp_path, monkeypatch, servers):
    path = tmp_path / "servers.json"
    path.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    monkeypatch.setenv("MCP_SERVERS_CONFIG", str(path))
    return path


# --- multi-server run through the loop -------------------------------------------------

async def test_multi_server_names_and_routing(settings, tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, [
        {"name": "alpha", "auth": "session", "url": "http://alpha.test/mcp"},
        {"name": "beta", "auth": "session", "url": "http://beta.test/mcp"},
    ])
    records: list = []
    http = httpx.AsyncClient(transport=_multi_mcp_transport(records))
    llm = MockLLM(script=[call(tool_model_name("beta", "beta_tool")), text("完成")])
    agent = await Agent.create(settings, llm=llm, http=http)
    try:
        status, body = await agent.runs.submit(
            "s_router", AgentMessageIn(text="go", idempotency_key="k1"))
        assert status == 202
        await agent.runs.drain()
        run = await db.fetchone(agent.conn, "SELECT status, error FROM runs WHERE run_id=?", (body["run_id"],))
        assert run["status"] == "succeeded" and run["error"] is None

        # the model saw both servers' tools namespaced mcp__<server>__<tool>,
        # next to the builtin ones
        seen = [t.name for t in llm.calls[0][1]]
        assert tool_model_name("alpha", "alpha_tool") in seen
        assert tool_model_name("beta", "beta_tool") in seen
        assert "get_current_time" in seen

        # both servers handshook at run start, in parallel with each other
        init_hosts = sorted(h for h, b in records if b.get("method") == "initialize")
        assert init_hosts == ["alpha.test", "beta.test"]

        # the beta tool_call routed to beta's connection only, with the bare
        # remote name on the wire
        tool_calls = [(h, b) for h, b in records if b.get("method") == "tools/call"]
        assert len(tool_calls) == 1
        host, body_ = tool_calls[0]
        assert host == "beta.test"
        assert body_["params"]["name"] == "beta_tool"

        # result wrapped as untrusted data under the model-facing name
        tool_msgs = [m for m in llm.calls[1][0] if m["role"] == "tool"]
        assert len(tool_msgs) == 1
        assert f"source=tool.{tool_model_name('beta', 'beta_tool')}" in tool_msgs[0]["content"].splitlines()[0]
    finally:
        await agent.stop()


# --- config loading ----------------------------------------------------------------------

def test_load_servers_resolution_and_degradation(settings, tmp_path, monkeypatch):
    # url_setting resolves from Settings; an entry whose url resolves to empty
    # is disabled; token falls back to the k_agent_mcp default
    path = _write_config(tmp_path, monkeypatch, [
        {"name": "hub", "url_setting": "hub_mcp_url"},
        {"name": "off", "url_setting": "hub_jobs_url"},  # "" in the base fixture -> disabled
    ])
    settings.hub_mcp_url = "http://hub.test/mcp"
    servers = load_servers(settings)
    assert [s.name for s in servers] == ["hub"]
    assert servers[0].url == "http://hub.test/mcp"
    assert servers[0].token == settings.k_agent_mcp

    # the file is re-read on every load — editing it takes effect immediately
    path.write_text(json.dumps({"servers": [{"name": "hub2", "url": "http://x/mcp"}]}), encoding="utf-8")
    assert [s.name for s in load_servers(settings)] == ["hub2"]

    # a missing file degrades to no MCP servers (builtin tools keep working)
    monkeypatch.setenv("MCP_SERVERS_CONFIG", str(tmp_path / "missing.json"))
    assert load_servers(settings) == []

    # a broken file degrades the same way
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("MCP_SERVERS_CONFIG", str(path))
    assert load_servers(settings) == []


def test_load_servers_skips_invalid_entries(settings, tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, [
        "nope",                                             # not an object
        {"name": "dup", "url": "http://a/mcp"},             # first wins
        {"name": "dup", "url": "http://b/mcp"},             # duplicate name skipped
        {"name": "x", "auth": "bearer", "url": "http://c/mcp"},  # unsupported auth
        {"url": "http://d/mcp"},                            # no name
    ])
    assert [s.name for s in load_servers(settings)] == ["dup"]