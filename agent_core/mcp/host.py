"""MCP host client (docs/07 §5).

One connection per run: initialize with the triple headers, tools/list
(raw names — the ToolRouter applies the mcp__<system>__ model-facing prefix),
tools/call pass-through. Minimal JSON-RPC 2.0 over HTTP POST — the mirror of
the control plane's v1 server.
"""

import json
import logging

import httpx

from agent_core.llm.base import ToolSpec

log = logging.getLogger("agent_core")

AUTH_LOST_CODE = -32001
AUTH_REQUIRED_CODE = -32002  # authorization gate hit: on-demand bind (docs/10 §7)
CLIENT_INFO = {"name": "agent-core", "version": "0.2.0"}
PROTOCOL_VERSION = "2025-03-26"


class MCPError(Exception):
    """Transport/protocol failure talking to the tool plane."""


class MCPAuthorizationLost(Exception):
    """The resolved user lost authorization; the run must fail without model feedback."""

    def __init__(self, stage: str = "tool_call", data: dict | None = None):
        super().__init__(f"authorization lost during {stage}")
        self.stage = stage  # "tools_list" (open/initialize) or "tool_call" (docs/07 §4.1)
        # The panel's gate payload (reauth link, system, ...) — relayed verbatim
        # into the run's terminal event; agent_core never reads its fields.
        self.data = data or {}


class MCPAuthorizationRequired(Exception):
    """The user lacks an authorization a tool needs; the run ends and the hub
    sends an on-demand bind link instead of feeding the error to the model.

    `data` is the panel's gate payload (which system, bind link, ...). It is
    relayed verbatim into the run's terminal event — agent_core never reads
    its fields (system isolation: the concept lives at the panel edge).
    """

    def __init__(self, stage: str = "tool_call", data: dict | None = None):
        super().__init__(f"authorization required during {stage}")
        self.stage = stage
        self.data = data or {}


class MCPConnection:
    def __init__(self, http: httpx.AsyncClient, url: str, token: str, session_id: str, run_id: str,
                 agent_user_id: str | None = None, tenant_id: str | None = None):
        self.http = http
        self.url = url
        self._headers = {
            "Authorization": f"Bearer {token}",
            "X-Session-Id": session_id,
            "X-Run-Id": run_id,
            "Content-Type": "application/json",
        }
        if agent_user_id:  # docs/13 §5.4: the panel resolves the user from this header
            self._headers["X-Agent-User-Id"] = agent_user_id
        if tenant_id:  # docs/14 T1: same trust anchor as X-Agent-User-Id
            self._headers["X-Tenant-Id"] = tenant_id
        self._id = 0
        self._stage = "tools_list"  # until the first tools/call switches it to "tool_call"

    async def _rpc(self, method: str, params: dict | None = None, *, notify: bool = False) -> dict:
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if not notify:
            self._id += 1
            payload["id"] = self._id
        if params is not None:
            payload["params"] = params
        try:
            r = await self.http.post(self.url, json=payload, headers=self._headers)
        except httpx.HTTPError as e:
            raise MCPError(f"mcp transport: {type(e).__name__}") from e
        if r.status_code == 401:
            raise MCPError("mcp unauthorized (check MCP_TOKEN against the panel's K_AGENT_MCP)")
        if r.status_code >= 400:
            raise MCPError(f"mcp http {r.status_code}")
        if r.status_code == 202 or not r.content:
            return {}
        try:
            body = r.json()
        except ValueError as e:
            raise MCPError("mcp invalid json") from e
        err = body.get("error")
        if err:
            code = err.get("code")
            if code == AUTH_LOST_CODE:
                raise MCPAuthorizationLost(self._stage, err.get("data"))
            if code == AUTH_REQUIRED_CODE:
                raise MCPAuthorizationRequired(self._stage, err.get("data"))
            raise MCPError(f"mcp error {code}: {err.get('message')}")
        return body.get("result") or {}

    async def initialize(self) -> None:
        await self._rpc("initialize", {"protocolVersion": PROTOCOL_VERSION,
                                       "capabilities": {}, "clientInfo": CLIENT_INFO})
        await self._rpc("notifications/initialized", notify=True)

    async def list_tools(self) -> list[tuple[ToolSpec, str, str]]:
        """Returns (spec, remote name, system) triples with the remote's raw
        names — the caller (ToolRouter) applies the mcp__<system>__ prefix.
        `system` is the panel's per-tool ownership tag (docs/14 T3); an empty
        string means the entry carried no system (the router skips it)."""
        res = await self._rpc("tools/list", {})
        out = []
        for t in res.get("tools", []):
            spec = ToolSpec(t["name"], t.get("description", ""), t.get("inputSchema") or {})
            out.append((spec, t["name"], t.get("system") or ""))
        return out

    async def call(self, remote_name: str, arguments: dict, context: dict | None) -> dict:
        self._stage = "tool_call"
        params: dict = {"name": remote_name, "arguments": arguments}
        if context:
            params["_meta"] = {"context": context}  # routing metadata; the server never shows it to the model
        res = await self._rpc("tools/call", params)
        text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        try:
            return json.loads(text)
        except ValueError:
            return {"result": text}