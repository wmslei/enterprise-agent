"""Unified tool router (docs/07 §5, docs/05 §6.3).

Owns the whole model-facing tool surface: the builtin Registry plus zero or
more MCP servers declared in config/mcp_servers.json. Merging builtin and MCP
tools, and routing every tool_call back to its origin, lives here — the run
loop only ever sees `specs()` and `call()`. MCP tools are namespaced
`mcp__<server>__<tool>`; builtin tools keep their bare names.

Like Registry, a ToolRouter is immutable: `with_tool` / `without` / `only`
return new routers sharing the same MCP connections and routes.
"""

import asyncio
import logging
from dataclasses import replace

from pydantic import ValidationError

from agent_core.llm.base import ToolSpec
from agent_core.mcp.config import MCPServerConfig, tool_model_name
from agent_core.mcp.host import MCPAuthorizationLost, MCPAuthorizationRequired, MCPConnection
from agent_core.tools.registry import Registry, Tool, ToolContext
from common.validation import validation_error_summary

log = logging.getLogger("agent_core")


class ToolRouter:
    """Builtin registry + live MCP connections + name routes for one run."""

    def __init__(self, registry: Registry,
                 conns: dict[str, MCPConnection],
                 routes: dict[str, tuple[str, str]],
                 mcp_specs: list[ToolSpec]):
        self.registry = registry
        self._conns = conns    # server name -> connection
        self._routes = routes  # model-facing name -> (server name, remote tool name)
        self._mcp_specs = mcp_specs

    # --- model-facing surface ------------------------------------------------------

    def specs(self) -> list[ToolSpec]:
        """Everything the model may call: builtin tools first, then MCP tools."""
        return self.registry.specs() + self._mcp_specs

    async def call(self, ctx: ToolContext, name: str, arguments: dict) -> dict:
        """Route one tool_call to its origin. MCPAuthorizationLost /
        MCPAuthorizationRequired always propagate — they are run-level events,
        never tool results for the model (docs/07 §5.2)."""
        route = self._routes.get(name)
        if route is not None:
            server, remote = route
            return await self._conns[server].call(remote, arguments, ctx.context)
        return await self._call_builtin(ctx, name, arguments)

    # --- builtin dispatch (semantics of the old run-loop _call_tool) ---------------

    async def _call_builtin(self, ctx: ToolContext, name: str, arguments: dict) -> dict:
        tool = self.registry.get(name)
        if not tool:
            return {"error": f"未知工具：{name}"}
        try:
            args = tool.args.model_validate(arguments)
        except ValidationError as e:
            # Name the failing fields — a bare "invalid arguments" gives the
            # model nothing to self-correct from (it can't tell a missing
            # field from an unknown one).
            return {"error": "参数不符合要求：" + validation_error_summary(e)}
        try:
            return await tool.handler(ctx, args)
        except (MCPAuthorizationLost, MCPAuthorizationRequired):
            raise
        except Exception:
            log.exception("builtin tool %s failed", name)
            return {"error": "工具执行失败"}

    # --- immutable variants (mirror Registry) ---------------------------------------

    def with_tool(self, tool: Tool) -> "ToolRouter":
        return ToolRouter(self.registry.with_tool(tool), self._conns, self._routes, self._mcp_specs)

    def without(self, *names: str) -> "ToolRouter":
        return ToolRouter(self.registry.without(*names), self._conns, self._routes, self._mcp_specs)

    def only(self, names: set[str]) -> "ToolRouter":
        return ToolRouter(self.registry.only(names), self._conns, self._routes, self._mcp_specs)


async def open_tool_plane(agent, session_id: str, run_id: str, registry: Registry,
                          agent_user_id: str | None = None,
                          tenant_id: str | None = None) -> ToolRouter:
    """Open every MCP server the tool plane knows about (in-memory registry,
    startup-loaded and periodically refreshed — docs/07 §5.1) in parallel,
    and return a router over `registry` (docs/07 §5.2).

    Auth and connection failures (MCPAuthorizationLost /
    MCPAuthorizationRequired / MCPError) propagate — the run fails
    deterministically before run.started (docs/07 §5.2). The registry file
    itself never fails a run: a missing/malformed config simply means fewer
    (or no) MCP servers, and builtin tools always survive.
    """
    entries: list[MCPServerConfig] = agent.plane.servers

    async def _open(entry: MCPServerConfig):
        conn = MCPConnection(agent.http, entry.url, entry.token, session_id, run_id, agent_user_id,
                             tenant_id=tenant_id)
        await conn.initialize()
        return entry, conn, await conn.list_tools()

    conns: dict[str, MCPConnection] = {}
    routes: dict[str, tuple[str, str]] = {}
    mcp_specs: list[ToolSpec] = []
    if entries:
        for entry, conn, tools in await asyncio.gather(*(_open(e) for e in entries)):
            conns[entry.name] = conn
            for spec, remote in tools:
                model_name = tool_model_name(entry.name, remote)
                if model_name in routes or registry.get(model_name) is not None:
                    log.warning("tool name %s collides with an existing tool; skipping", model_name)
                    continue
                routes[model_name] = (entry.name, remote)
                mcp_specs.append(replace(spec, name=model_name))
    return ToolRouter(registry, conns, routes, mcp_specs)