import json
import logging
import os
import re
from dataclasses import dataclass, field, fields

log = logging.getLogger("control_plane")

# Development-only defaults, matching mock_internal's and gateway's defaults.
# Always override outside local demos. Keys are per-direction secrets (docs/06 §6).
DEV_K_TO_AGENT = "dev-only-to-agent-key"
DEV_K_AGENT_TO_HUB = "dev-only-agent-to-hub-key"
DEV_K_GATEWAY_TO_HUB = "dev-only-gateway-to-hub-key"
DEV_K_AGENT_MCP = "dev-only-agent-to-hub-mcp-key"
DEV_K_AGENT_JOBS = "dev-only-agent-to-hub-jobs-key"
DEV_K_HUB_TO_GATEWAY = "dev-only-hub-to-gateway-key"
DEV_VAULT_KEY = "mH87HzzCddk5o-6BTT150en2DY3c33vNru4n8YY16d4="

_SYSTEM_KEY_RE = re.compile(r"^[a-z0-9_]+$")


@dataclass
class SystemConfig:
    """One logical internal system the hub can talk to (docs/10 §3).

    api_url: server-side calls; public_url: browser-facing (authorize pages).
    Both are full base URLs including any path namespace (e.g.
    http://host:8001/oa) — code appends business paths only, never a
    /{system} prefix. public_url defaults to api_url — same in the mock,
    may differ in real deploys.
    """
    key: str
    display_name: str
    api_url: str
    client_id: str
    client_secret: str
    webhook_secret: str
    scopes: str
    public_url: str = ""

    def __post_init__(self):
        if not self.key or not _SYSTEM_KEY_RE.match(self.key):
            raise ValueError(f"invalid system key: {self.key!r} (must match [a-z0-9_]+)")
        self.api_url = self.api_url.rstrip("/")
        self.public_url = (self.public_url or self.api_url).rstrip("/")


def parse_systems(raw: str) -> dict[str, SystemConfig]:
    """Parse OAUTH_SYSTEMS_JSON. Fail fast on anything malformed (docs/10 §3)."""
    try:
        items = json.loads(raw)
    except ValueError as e:
        raise ValueError(f"OAUTH_SYSTEMS_JSON is not valid JSON: {e}") from e
    if not isinstance(items, list) or not items:
        raise ValueError("OAUTH_SYSTEMS_JSON must be a non-empty JSON array")
    systems: dict[str, SystemConfig] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"OAUTH_SYSTEMS_JSON entry must be an object: {item!r}")
        missing = [k for k in ("key", "display_name", "api_url", "client_id", "client_secret",
                               "webhook_secret", "scopes") if not item.get(k)]
        if missing:
            raise ValueError(f"OAUTH_SYSTEMS_JSON entry missing fields {missing}: {item!r}")
        cfg = SystemConfig(
            key=item["key"], display_name=item["display_name"], api_url=item["api_url"],
            client_id=item["client_id"], client_secret=item["client_secret"],
            webhook_secret=item["webhook_secret"], scopes=item["scopes"],
            public_url=item.get("public_url", ""),
        )
        if cfg.key in systems:
            raise ValueError(f"duplicate system key: {cfg.key!r}")
        systems[cfg.key] = cfg
    return systems


def parse_job_webhook_secrets(raw: str) -> dict[str, str]:
    """Parse JOBS_WEBHOOK_SECRETS_JSON: {server: X-Webhook-Secret} for the job
    callback relay edge (docs/12 §7.6). Fail fast on anything malformed."""
    try:
        items = json.loads(raw)
    except ValueError as e:
        raise ValueError(f"JOBS_WEBHOOK_SECRETS_JSON is not valid JSON: {e}") from e
    if not isinstance(items, dict) or not items:
        raise ValueError("JOBS_WEBHOOK_SECRETS_JSON must be a non-empty JSON object {server: secret}")
    for k, v in items.items():
        if not isinstance(k, str) or not isinstance(v, str) or not v:
            raise ValueError(f"JOBS_WEBHOOK_SECRETS_JSON entries must be non-empty strings: {items!r}")
    return dict(items)


@dataclass
class Settings:
    db_path: str = "data/control_plane.db"
    agent_api_url: str = "http://localhost:8000"  # agent command plane
    gateway_api_url: str = "http://localhost:8002"   # gateway ops API
    hub_public_url: str = "http://localhost:8003"  # browser-facing control plane URL (OAuth links)
    k_to_agent: str = DEV_K_TO_AGENT          # control plane -> agent (Bearer on command plane)
    k_agent_to_hub: str = DEV_K_AGENT_TO_HUB  # agent -> control plane (webhook HMAC)
    k_gateway_to_hub: str = DEV_K_GATEWAY_TO_HUB    # gateway -> control plane (webhook HMAC)
    k_agent_mcp: str = DEV_K_AGENT_MCP        # agent -> control plane MCP server (Bearer); the agent-side MCP token lives in mcp_servers.json
    k_agent_jobs: str = DEV_K_AGENT_JOBS      # agent -> control plane jobs router (Bearer); the agent-side jobs token lives in jobs_servers.json
    k_hub_to_gateway: str = DEV_K_HUB_TO_GATEWAY    # control plane -> gateway (ops API HMAC)
    systems: dict[str, SystemConfig] = field(default_factory=dict)  # sole source of system config (docs/10 §3)
    jobs_webhook_secrets: dict[str, str] = field(default_factory=dict)  # job server -> relay edge secret (docs/12 §7.6); empty disables the relay edge
    default_bind_system: str = "hr"  # system used when /oauth/bind gets no explicit system param
    oauth_redirect_uri: str = ""  # global; system is carried by the ticket, not the URL
    vault_key: str = DEV_VAULT_KEY
    pending_ttl: int = 1800
    notice_interval: int = 600  # rate limit for "account unavailable" / reauth notices
    daily_token_quota: int = 0  # per-user tokens per day; 0 = unlimited (docs/05 §12.4)
    executing_retry_after: int = 30
    bind_pending_ttl: int = 1800
    ticket_ttl: int = 600  # one-shot oauth ticket lifetime (renamed from bind_session_ttl, docs/10 §5)
    reconcile_interval: float = 30.0  # webhook-loss patrol cadence (docs/05 §5.5); 0 disables
    background: bool = True  # start background loops (outbox, inbox consumers, maintenance)

    def __post_init__(self):
        self.hub_public_url = self.hub_public_url.rstrip("/")
        self.agent_api_url = self.agent_api_url.rstrip("/")
        self.gateway_api_url = self.gateway_api_url.rstrip("/")
        self.oauth_redirect_uri = self.oauth_redirect_uri or f"{self.hub_public_url}/oauth/callback"
        if not self.systems:
            raise ValueError("settings.systems is empty; set OAUTH_SYSTEMS_JSON (docs/10 §3, fail fast)")
        if self.default_bind_system not in self.systems:
            # fall back to the only/first configured system (docs/10 §3)
            self.default_bind_system = next(iter(self.systems))

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        env = {
            "db_path": "DB_PATH", "agent_api_url": "AGENT_API_URL", "gateway_api_url": "GATEWAY_API_URL",
            "hub_public_url": "HUB_PUBLIC_URL", "k_to_agent": "K_TO_AGENT",
            "k_agent_to_hub": "K_AGENT_TO_HUB", "k_gateway_to_hub": "K_GATEWAY_TO_HUB",
            "k_agent_mcp": "K_AGENT_MCP", "k_agent_jobs": "K_AGENT_JOBS",
            "k_hub_to_gateway": "K_HUB_TO_GATEWAY",
            "oauth_redirect_uri": "OAUTH_REDIRECT_URI", "vault_key": "VAULT_KEY",
            "reconcile_interval": "RECONCILE_INTERVAL",
            "daily_token_quota": "DAILY_TOKEN_QUOTA",
            "default_bind_system": "DEFAULT_BIND_SYSTEM",
        }
        types = {f.name: f.type for f in fields(cls)}
        kwargs = {}
        for name, var in env.items():
            raw = os.getenv(var)
            if raw is None or raw == "":
                continue
            t = types[name]
            kwargs[name] = (
                raw.lower() in ("1", "true", "yes") if t is bool else
                int(raw) if t is int else float(raw) if t is float else raw
            )
        raw_systems = os.getenv("OAUTH_SYSTEMS_JSON", "")
        if not raw_systems:
            raise ValueError("OAUTH_SYSTEMS_JSON is required and must be a non-empty JSON array (docs/10 §3)")
        kwargs["systems"] = parse_systems(raw_systems)
        raw_job_secrets = os.getenv("JOBS_WEBHOOK_SECRETS_JSON", "")
        if raw_job_secrets:
            kwargs["jobs_webhook_secrets"] = parse_job_webhook_secrets(raw_job_secrets)
        s = cls(**kwargs)
        dev_secrets = {c.client_secret or c.webhook_secret for c in s.systems.values()}
        if DEV_VAULT_KEY == s.vault_key or any(x.startswith("dev-only") for x in dev_secrets):
            log.warning("using development default secrets; set VAULT_KEY / OAUTH_SYSTEMS_JSON / K_* before real use")
        return s
