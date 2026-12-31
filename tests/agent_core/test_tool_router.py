"""Tool-router tests (docs/07 §5, docs/05 §6.3, docs/14 T3).

The single-endpoint MCP plane end to end: one panel endpoint (settings.mcp_url),
model-facing names are mcp__<system>__<tool> using the panel's per-tool
`system` tag, and each tool_call routes back with the bare remote name.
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

# What the panel's tools/list returns: two tagged tools, one untagged,
# one duplicate (same system+tool) that must be skipped.
PANEL_TOOLS = [
    {"name": "media_search", "system": "oa", "description": "oa tool",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "todo_list", "system": "oa", "description": "oa tool",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "untagged_tool", "description": "no system tag",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "media_search", "system": "oa", "description": "dup",
     "inputSchema": {"type": "object", "properties": {}}},
]


def _panel_mcp_transport(records):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        records.append(body)
        if request.url.path != "/mcp":  # emitter webhooks etc.
            return httpx.Response(200, json={"ok": True})
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                "serverInfo": {"name": "panel", "version": "0"}}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"tools": PANEL_TOOLS}})
        if method == "tools/call":
            out = {"content": [{"type": "text",
                                "text": json.dumps({"tool": body["params"]["name"]})}],
                   "isError": False}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": out})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "error": {
            "code": -32601, "message": "method not found"}})
    return httpx.MockTransport(handler)


async def test_single_endpoint_names_and_routing(settings):
    settings.mcp_url = "http://panel.test/mcp"
    settings.mcp_token = "tok"
    records: list = []
    http = httpx.AsyncClient(transport=_panel_mcp_transport(records))
    llm = MockLLM(script=[call(tool_model_name("oa", "media_search")), text("完成")])
    agent = await Agent.create(settings, llm=llm, http=http)
    try:
        status, body = await agent.runs.submit(
            "s_router", AgentMessageIn(text="go", idempotency_key="k1"))
        assert status == 202
        await agent.runs.drain()
        run = await db.fetchone(agent.conn, "SELECT status, error FROM runs WHERE run_id=?", (body["run_id"],))
        assert run["status"] == "succeeded" and run["error"] is None

        # the model saw the panel's tools namespaced mcp__<system>__<tool>,
        # next to the builtin ones; the untagged tool and the duplicate are gone
        seen = [t.name for t in llm.calls[0][1]]
        assert tool_model_name("oa", "media_search") in seen
        assert tool_model_name("oa", "todo_list") in seen
        assert "get_current_time" in seen
        assert not any("untagged" in n for n in seen)
        assert len([n for n in seen if n == tool_model_name("oa", "media_search")]) == 1

        # the panel handshook exactly once, at run start
        init = [b for b in records if b.get("method") == "initialize"]
        assert len(init) == 1

        # the tool_call routed with the bare remote name on the wire
        tool_calls = [b for b in records if b.get("method") == "tools/call"]
        assert len(tool_calls) == 1
        assert tool_calls[0]["params"]["name"] == "media_search"

        # result wrapped as untrusted data under the model-facing name
        tool_msgs = [m for m in llm.calls[1][0] if m["role"] == "tool"]
        assert len(tool_msgs) == 1
        assert f"source=tool.{tool_model_name('oa', 'media_search')}" in tool_msgs[0]["content"].splitlines()[0]
    finally:
        await agent.stop()
