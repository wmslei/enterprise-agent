"""MCP server registry (docs/07 §5.1).

Servers are declared in a JSON config file — default
`config/mcp_servers.json` at the repository root, overridable via the
`MCP_SERVERS_CONFIG` env var — and the file is re-read on every `load_servers`
call (no caching), so adding/removing an MCP server is a config change, not a
code change. Each entry resolves its url (and token) from Settings attributes
(`url_setting` / `token_setting`, or literal `url` / `token`), keeping endpoints
and secrets in environment config. An entry whose url resolves to empty is
disabled; a missing or broken file degrades to "no MCP servers" (builtin tools
keep working).

Model-facing tool names are globally namespaced: `mcp__<server>__<tool>`
(docs/05 §6.3 double-underscore convention, shared with builtin tools).

`auth: session` connections always carry the triple:
`Authorization: Bearer ${token}` + `X-Session-Id` + `X-Run-Id` (05 §7.1;
the agent's whole job is to carry and pass them through, never to parse
or store them).
"""

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("agent_core")

TOOL_PREFIX = "mcp__"  # global namespace for every MCP tool, all servers (docs/05 §6.3)

_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "mcp_servers.json"


def tool_model_name(server: str, tool: str) -> str:
    """Model-facing name of an MCP tool: mcp__<server>__<tool> (05 §6.3)."""
    return f"{TOOL_PREFIX}{server}__{tool}"


@dataclass(frozen=True)
class MCPServerConfig:
    name: str
    auth: str
    url: str
    token: str


def _resolve(entry: dict, settings, key: str, default_setting: str | None = None) -> str:
    """Literal `url`/`token` wins; otherwise resolve `<key>_setting` (falling
    back to `default_setting`) as a Settings attribute name."""
    literal = entry.get(key)
    if isinstance(literal, str) and literal:
        return literal
    attr = entry.get(f"{key}_setting")
    if not isinstance(attr, str) or not attr:
        attr = default_setting
    if not attr:
        return ""
    value = getattr(settings, attr, "")
    return value if isinstance(value, str) else ""


def load_servers(settings) -> list[MCPServerConfig]:
    """Read the JSON config fresh on every call. Missing/broken files and
    invalid entries degrade safely (warning + skip) rather than failing the
    run — the agent keeps its builtin tools."""
    path = Path(os.environ.get("MCP_SERVERS_CONFIG") or _DEFAULT_CONFIG_PATH)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        log.warning("MCP server config %s not found; running without MCP tools", path)
        return []
    except (OSError, ValueError):
        log.warning("MCP server config %s unreadable; running without MCP tools", path, exc_info=True)
        return []
    entries = raw.get("servers") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        log.warning("MCP server config %s has no 'servers' list; running without MCP tools", path)
        return []
    out: list[MCPServerConfig] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            log.warning("skipping non-object MCP server entry: %r", entry)
            continue
        name = entry.get("name")
        auth = entry.get("auth", "session")
        if not isinstance(name, str) or not name or name in seen:
            log.warning("skipping invalid/duplicate MCP server entry: %r", entry)
            continue
        if auth != "session":
            log.warning("skipping MCP server %s: unsupported auth %r", name, auth)
            continue
        url = _resolve(entry, settings, "url")
        if not url:
            log.info("MCP server %s disabled (url resolves to empty)", name)
            continue
        token = _resolve(entry, settings, "token", default_setting="k_agent_mcp")
        seen.add(name)
        out.append(MCPServerConfig(name=name, auth=auth, url=url, token=token))
    return out
