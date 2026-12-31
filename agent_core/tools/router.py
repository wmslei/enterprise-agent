"""Unified tool router (docs/07 §5, docs/05 §6.3, docs/14 T3).

Owns the whole model-facing tool surface: the builtin Registry plus the tools
of the single panel MCP endpoint (Settings.mcp_url). Merging builtin and MCP
tools, and routing every tool_call back to the remote, lives here — the run
loop only ever sees `specs()` and `call()`. MCP tools are namespaced
`mcp__<system>__<tool>` (the system tag comes from the panel's tools/list);
builtin tools keep their bare names.

Like Registry, a ToolRouter is immutable: `with_tool` / `without` / `only`
return new routers sharing the same MCP connection and routes.
"""

import logging
from dataclasses import replace

from pydantic import ValidationError

from agent_core.llm.base import ToolSpec
from agent_core.mcp.config import tool_model_name
from agent_core.mcp.host import MCPAuthorizationLost, MCPAuthorizationRequired, MCPConnection
from agent_core.tools.registry import Registry, Tool, ToolContext
from common.validation import validation_error_summary

log = logging.getLogger("agent_core")


class ToolRouter:
    """Builtin registry + the live panel MCP connection + name routes for one run."""

    def __init__(self, registry: Registry,
                 conn: MCPConnection | None,
                 routes: dict[str, str],
                 mcp_specs: list[ToolSpec]):
        self.registry = registry
        self._conn = conn      # the panel MCP connection (None when disabled)
        self._routes = routes  # model-facing name -> remote tool name
        self._mcp_specs = mcp_specs

    # --- model-facing surface ------------------------------------------------------

    def specs(self) -> list[ToolSpec]:
        """Everything the model may call: builtin tools first, then MCP tools."""
        return self.registry.specs() + self._mcp_specs

    async def call(self, ctx: ToolContext, name: str, arguments: dict) -> dict:
        """Route one tool_call to its origin. MCPAuthorizationLost /
        MCPAuthorizationRequired always propagate — they are run-level events,
        never tool results for the model (docs/07 §5.2)."""
        remote = self._routes.get(name)
        if remote is not None:
            return await self._conn.call(remote, arguments, ctx.context)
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
        return ToolRouter(self.registry.with_tool(tool), self._conn, self._routes, self._mcp_specs)

    def without(self, *names: str) -> "ToolRouter":
        return ToolRouter(self.registry.without(*names), self._conn, self._routes, self._mcp_specs)

    def only(self, names: set[str]) -> "ToolRouter":
        return ToolRouter(self.registry.only(names), self._conn, self._routes, self._mcp_specs)


async def open_tool_plane(agent, session_id: str, run_id: str, registry: Registry,
                          agent_user_id: str | None = None,
                          tenant_id: str | None = None) -> ToolRouter:
    """Open the single panel MCP endpoint (docs/14 T3) and return a router over
    `registry` (docs/07 §5.2).

    Auth and connection failures (MCPAuthorizationLost /
    MCPAuthorizationRequired / MCPError) propagate — the run fails
    deterministically before run.started (docs/07 §5.2). An empty mcp_url
    simply disables the MCP surface: builtin tools always survive.
    """
    routes: dict[str, str] = {}
    mcp_specs: list[ToolSpec] = []
    conn: MCPConnection | None = None
    if agent.s.mcp_url:
        conn = MCPConnection(agent.http, agent.s.mcp_url, agent.s.mcp_token, session_id, run_id,
                             agent_user_id, tenant_id=tenant_id)
        await conn.initialize()
        for spec, remote, system in await conn.list_tools():
            if not system:
                # the panel always tags tools with their system (docs/14 T2);
                # an untagged entry cannot be namespaced — skip it, never guess.
                log.warning("tool %r from the panel carries no system tag; skipping", remote)
                continue
            model_name = tool_model_name(system, remote)
            if model_name in routes or registry.get(model_name) is not None:
                log.warning("tool name %s collides with an existing tool; skipping", model_name)
                continue
            routes[model_name] = remote
            mcp_specs.append(replace(spec, name=model_name))
    return ToolRouter(registry, conn, routes, mcp_specs)
