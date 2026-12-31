"""MCP naming conventions (docs/05 §6.3, docs/14 T3).

The tool plane is a single panel endpoint (Settings.mcp_url) — no registry
file, no server list. The panel's tools/list tags every tool with its owning
`system`, and the model-facing name is namespaced `mcp__<system>__<tool>`:
unique within a tenant, isolated across tenants by construction.
"""

TOOL_PREFIX = "mcp__"  # global namespace for every MCP tool (docs/05 §6.3)


def tool_model_name(system: str, tool: str) -> str:
    """Model-facing name of an MCP tool: mcp__<system>__<tool> (docs/14 §7 决策 4)."""
    return f"{TOOL_PREFIX}{system}__{tool}"
