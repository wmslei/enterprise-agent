import logging
import os
from dataclasses import dataclass, fields

log = logging.getLogger("control_plane")

# Development-only defaults, matching mock_internal's and gateway's defaults.
# Always override outside local demos. Keys are per-direction secrets (docs/06 §6).
DEV_K_TO_AGENT = "dev-only-to-agent-key"
DEV_K_AGENT_TO_HUB = "dev-only-agent-to-hub-key"
DEV_K_GATEWAY_TO_HUB = "dev-only-gateway-to-hub-key"
DEV_K_INTERNAL_TO_HUB = "dev-only-internal-to-hub-key"
DEV_K_AGENT_MCP = "dev-only-agent-to-hub-mcp-key"
DEV_K_HUB_TO_GATEWAY = "dev-only-hub-to-gateway-key"
DEV_OAUTH_SECRET = "dev-only-oauth-client-secret"
DEV_VAULT_KEY = "mH87HzzCddk5o-6BTT150en2DY3c33vNru4n8YY16d4="


@dataclass
class Settings:
    db_path: str = "data/control_plane.db"
    agent_api_url: str = "http://localhost:8000"  # agent command plane
    gateway_api_url: str = "http://localhost:8002"   # gateway ops API
    internal_api_url: str = "http://localhost:8001"
    internal_public_url: str = ""  # browser-facing internal system URL; defaults to internal_api_url
    hub_public_url: str = "http://localhost:8003"  # browser-facing control plane URL (OAuth links)
    k_to_agent: str = DEV_K_TO_AGENT          # control plane -> agent (Bearer on command plane)
    k_agent_to_hub: str = DEV_K_AGENT_TO_HUB  # agent -> control plane (webhook HMAC)
    k_gateway_to_hub: str = DEV_K_GATEWAY_TO_HUB    # gateway -> control plane (webhook HMAC)
    k_internal_to_hub: str = DEV_K_INTERNAL_TO_HUB  # mock_internal -> control plane (webhook HMAC)
    k_agent_mcp: str = DEV_K_AGENT_MCP        # agent -> control plane MCP (Bearer)
    k_hub_to_gateway: str = DEV_K_HUB_TO_GATEWAY    # control plane -> gateway (ops API HMAC)
    oauth_client_id: str = "enterprise-agent-hub"
    oauth_client_secret: str = DEV_OAUTH_SECRET
    oauth_redirect_uri: str = ""
    oauth_scopes: str = "profile approvals:read approvals:write docs:read"
    vault_key: str = DEV_VAULT_KEY
    pending_ttl: int = 1800
    notice_interval: int = 600  # rate limit for "account unavailable" / reauth notices
    daily_token_quota: int = 0  # per-user tokens per day; 0 = unlimited (docs/05 §12.4)
    executing_retry_after: int = 30
    bind_pending_ttl: int = 1800
    bind_session_ttl: int = 600
    reconcile_interval: float = 30.0  # webhook-loss patrol cadence (docs/05 §5.5); 0 disables
    background: bool = True  # start background loops (outbox, inbox consumers, maintenance)

    def __post_init__(self):
        self.hub_public_url = self.hub_public_url.rstrip("/")
        self.agent_api_url = self.agent_api_url.rstrip("/")
        self.gateway_api_url = self.gateway_api_url.rstrip("/")
        self.internal_api_url = self.internal_api_url.rstrip("/")
        self.internal_public_url = (self.internal_public_url or self.internal_api_url).rstrip("/")
        self.oauth_redirect_uri = self.oauth_redirect_uri or f"{self.hub_public_url}/oauth/callback"

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        env = {
            "db_path": "DB_PATH", "agent_api_url": "AGENT_API_URL", "gateway_api_url": "GATEWAY_API_URL",
            "internal_api_url": "INTERNAL_API_URL", "internal_public_url": "INTERNAL_PUBLIC_URL",
            "hub_public_url": "HUB_PUBLIC_URL", "k_to_agent": "K_TO_AGENT",
            "k_agent_to_hub": "K_AGENT_TO_HUB", "k_gateway_to_hub": "K_GATEWAY_TO_HUB",
            "k_internal_to_hub": "K_INTERNAL_TO_HUB", "k_agent_mcp": "K_AGENT_MCP",
            "k_hub_to_gateway": "K_HUB_TO_GATEWAY", "oauth_client_id": "OAUTH_CLIENT_ID",
            "oauth_client_secret": "OAUTH_CLIENT_SECRET", "oauth_redirect_uri": "OAUTH_REDIRECT_URI",
            "oauth_scopes": "OAUTH_SCOPES", "vault_key": "VAULT_KEY",
            "reconcile_interval": "RECONCILE_INTERVAL",
            "daily_token_quota": "DAILY_TOKEN_QUOTA",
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
        s = cls(**kwargs)
        if DEV_VAULT_KEY == s.vault_key or DEV_OAUTH_SECRET == s.oauth_client_secret:
            log.warning("using development default secrets; set VAULT_KEY / OAUTH_CLIENT_SECRET / K_* before real use")
        return s