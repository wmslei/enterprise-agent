"""Tool-router tests (docs/07 §5, docs/05 §6.3).

The multi-MCP plane end to end: servers come from the JSON registry file
(here two, via literal url/token), model-facing names are
mcp__<server>__<tool>, and each tool_call routes back through the router to
the owning server. Registry-file loading/validation/refresh has its own file
(test_mcp_plane.py).
"""

import json

import httpx
import pytest

from agent_core import db
from agent_core.core import Agent
from agent_core.llm.mock import MockLLM, call, text
from agent_core.mcp.config import tool_model_name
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


async def test_multi_server_names_and_routing(settings, tmp_path):
    cfg = tmp_path / "servers.json"
    cfg.write_text(json.dumps({"servers": [
        {"name": "alpha", "auth": "session", "url": "http://alpha.test/mcp", "token": "ta"},
        {"name": "beta", "auth": "session", "url": "http://beta.test/mcp", "token": "tb"},
    ]}), encoding="utf-8")
    settings.mcp_servers_config = str(cfg)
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
