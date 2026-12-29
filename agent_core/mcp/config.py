"""MCP server registry (docs/07 §5.1).

The whole tool plane is driven by one JSON config file — default
`config/mcp_servers.json` (gitignored; copy from `config/mcp_servers.example.json`),
path overridable via Settings.mcp_servers_config / MCP_SERVERS_CONFIG. The
ToolPlane loads it at startup and re-reads it periodically; there is no
env/Settings fallback — a missing or malformed file never invents servers.

Validation is strict and all-or-nothing: any problem (including duplicate
server names) rejects the whole file, and the plane keeps its previous state.

Model-facing tool names are globally namespaced: `mcp__<server>__<tool>`
(docs/05 §6.3 double-underscore convention, shared with builtin tools).

`auth: session` connections always carry the triple:
`Authorization: Bearer ${token}` + `X-Session-Id` + `X-Run-Id` (05 §7.1;
the agent's whole job is to carry and pass them through, never to parse
or store them).
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("agent_core")

TOOL_PREFIX = "mcp__"  # global namespace for every MCP tool, all servers (docs/05 §6.3)


def tool_model_name(server: str, tool: str) -> str:
    """Model-facing name of an MCP tool: mcp__<server>__<tool> (05 §6.3)."""
    return f"{TOOL_PREFIX}{server}__{tool}"


@dataclass(frozen=True)
class MCPServerConfig:
    name: str
    auth: str
    url: str
    token: str


class MCPConfigError(ValueError):
    """The config file is malformed — the whole file is rejected (docs/07 §5.1)."""


def parse_servers(raw) -> list[MCPServerConfig]:
    """Strict, all-or-nothing validation: any problem raises MCPConfigError
    and the caller keeps whatever it had (never a partial update). Server
    names must be unique."""
    if not isinstance(raw, dict):
        raise MCPConfigError("top level must be a JSON object")
    entries = raw.get("servers")
    if not isinstance(entries, list):
        raise MCPConfigError("missing 'servers' list")
    out: list[MCPServerConfig] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise MCPConfigError(f"server entry must be an object: {entry!r}")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise MCPConfigError(f"server entry needs a non-empty 'name': {entry!r}")
        if name in seen:
            raise MCPConfigError(f"duplicate server name {name!r} (names must be unique)")
        auth = entry.get("auth", "session")
        if auth != "session":
            raise MCPConfigError(f"server {name!r}: unsupported auth {auth!r} (only 'session')")
        url = entry.get("url")
        if not isinstance(url, str) or not url:
            raise MCPConfigError(f"server {name!r}: 'url' must be a non-empty string")
        token = entry.get("token", "")
        if not isinstance(token, str):
            raise MCPConfigError(f"server {name!r}: 'token' must be a string")
        seen.add(name)
        out.append(MCPServerConfig(name=name, auth=auth, url=url, token=token))
    return out


def load_servers(config_path: str | Path) -> list[MCPServerConfig]:
    """Read + parse the file. Raises OSError / MCPConfigError (a ValueError)
    on any problem — the caller (ToolPlane) decides how to degrade."""
    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    return parse_servers(raw)
