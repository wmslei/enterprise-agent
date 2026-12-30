"""Job server registry (docs/12 §7.1), mirroring the MCP server registry.

The job plane is driven by one JSON config file — default
`config/jobs_servers.json` (gitignored; copy from
`config/jobs_servers.example.json`), path overridable via
Settings.jobs_servers_config / JOBS_SERVERS_CONFIG. The JobPlane loads it at
startup and re-reads it periodically; there is no env/Settings fallback — a
missing or malformed file never invents servers.

Validation is strict and all-or-nothing: any problem (including duplicate
server names) rejects the whole file, and the plane keeps its previous state.

Model-facing job kinds are namespaced `job__<server>__<kind>` so kinds from
different job servers never collide (mirrors the `mcp__<server>__<tool>`
convention, docs/05 §6.3). Builtin kinds (subagent) are not namespaced.

Every job server is called with the session triple:
`Authorization: Bearer ${token}` + `X-Session-Id` + `X-Run-Id` (docs/12 §7.1).
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("agent_core")

KIND_PREFIX = "job__"  # global namespace for every discovered job kind (docs/12 §7.3)


def kind_model_name(server: str, kind: str) -> str:
    """Model-facing name of a discovered job kind: job__<server>__<kind>."""
    return f"{KIND_PREFIX}{server}__{kind}"


@dataclass(frozen=True)
class JobServerConfig:
    name: str
    url: str
    token: str
    mode: str = "poll"           # "poll" | "webhook" (docs/12 §7.4)
    webhook_secret: str = ""     # required when mode == "webhook"


class JobsConfigError(ValueError):
    """The config file is malformed — the whole file is rejected (docs/07 §5.1)."""


def parse_servers(raw) -> list[JobServerConfig]:
    """Strict, all-or-nothing validation: any problem raises JobsConfigError
    and the caller keeps whatever it had (never a partial update). Server
    names must be unique."""
    if not isinstance(raw, dict):
        raise JobsConfigError("top level must be a JSON object")
    entries = raw.get("servers")
    if not isinstance(entries, list):
        raise JobsConfigError("missing 'servers' list")
    out: list[JobServerConfig] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise JobsConfigError(f"server entry must be an object: {entry!r}")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise JobsConfigError(f"server entry needs a non-empty 'name': {entry!r}")
        if name in seen:
            raise JobsConfigError(f"duplicate server name {name!r} (names must be unique)")
        url = entry.get("url")
        if not isinstance(url, str) or not url:
            raise JobsConfigError(f"server {name!r}: 'url' must be a non-empty string")
        token = entry.get("token", "")
        if not isinstance(token, str):
            raise JobsConfigError(f"server {name!r}: 'token' must be a string")
        mode = entry.get("mode", "poll")
        if mode not in ("poll", "webhook"):
            raise JobsConfigError(f"server {name!r}: 'mode' must be 'poll' or 'webhook'")
        webhook_secret = entry.get("webhook_secret", "")
        if not isinstance(webhook_secret, str):
            raise JobsConfigError(f"server {name!r}: 'webhook_secret' must be a string")
        if mode == "webhook" and not webhook_secret:
            raise JobsConfigError(f"server {name!r}: mode 'webhook' requires a non-empty 'webhook_secret'")
        seen.add(name)
        out.append(JobServerConfig(name=name, url=url, token=token,
                                   mode=mode, webhook_secret=webhook_secret))
    return out


def load_servers(config_path: str | Path) -> list[JobServerConfig]:
    """Read + parse the file. Raises OSError / JobsConfigError (a ValueError)
    on any problem — the caller (JobPlane) decides how to degrade."""
    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    return parse_servers(raw)