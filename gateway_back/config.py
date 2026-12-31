import logging
import os
from dataclasses import dataclass, field, fields

log = logging.getLogger("gateway_back")

# Development-only defaults, matching the peers' defaults (docs/06 §6).
# Always override outside local demos.
DEV_K_FRONT_TO_BACK = "dev-only-front-to-back-key"
DEV_K_BACK_TO_FRONT = "dev-only-back-to-front-key"
DEV_K_PANEL_TO_BACK = "dev-only-panel-to-back-key"
DEV_K_BACK_TO_PANEL = "dev-only-back-to-panel-key"
DEV_K_BACK_TO_AGENT = "dev-only-to-agent-key"  # same value as the agent's K_TO_AGENT


@dataclass
class Settings:
    db_path: str = "data/gateway_back.db"
    front_api_url: str = "http://localhost:8002"      # gateway-front ops API (back -> front)
    agent_api_url: str = "http://localhost:8000"      # agent command plane (back -> agent)
    panel_public_url: str = "http://localhost:8003"   # browser-facing panel URL (binding links)
    panel_webhook_url: str = "http://localhost:8003/webhooks/back"  # back -> panel action webhook
    k_front_to_back: str = DEV_K_FRONT_TO_BACK   # front -> back webhook HMAC (verify)
    k_back_to_front: str = DEV_K_BACK_TO_FRONT   # back -> front ops API HMAC (sign)
    k_panel_to_back: str = DEV_K_PANEL_TO_BACK   # panel -> back REST HMAC (verify)
    k_back_to_panel: str = DEV_K_BACK_TO_PANEL   # back -> panel webhook HMAC (sign)
    k_back_to_agent: str = DEV_K_BACK_TO_AGENT   # back -> agent command plane Bearer
    k_agent_to_back: str = "dev-only-agent-to-back-key"  # agent -> back event webhook HMAC (verify)
    daily_token_quota: int = 0  # per-user tokens per day (docs/05 §12.4); 0 = unlimited
    # docs/14 T4: per-tenant whole-tenant daily spend ceilings, e.g.
    # {"acme": 5000000}; a tenant missing from the map has no tenant ceiling.
    # Env TENANT_DAILY_TOKEN_QUOTA_JSON (parsed in from_env).
    tenant_daily_token_quotas: dict = field(default_factory=dict)
    bind_state_ttl: int = 600        # binding state lives 10 minutes
    bind_throttle_window: int = 60   # at most 1 binding link per identity per window
    notice_interval: int = 600       # rate limit for fixed rejection notices (quota/disabled)
    reconcile_interval: float = 30.0  # webhook-loss patrol cadence; 0 disables
    background: bool = True          # start background loops (outbox, inbox, reconcile)

    def __post_init__(self):
        self.front_api_url = self.front_api_url.rstrip("/")
        self.agent_api_url = self.agent_api_url.rstrip("/")
        self.panel_public_url = self.panel_public_url.rstrip("/")
        self.panel_webhook_url = self.panel_webhook_url.rstrip("/")

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        env = {
            "db_path": "BACK_DB_PATH", "front_api_url": "FRONT_API_URL",
            "agent_api_url": "AGENT_API_URL", "panel_public_url": "PANEL_PUBLIC_URL",
            "panel_webhook_url": "PANEL_WEBHOOK_URL",
            "k_front_to_back": "K_FRONT_TO_BACK", "k_back_to_front": "K_BACK_TO_FRONT",
            "k_panel_to_back": "K_PANEL_TO_BACK", "k_back_to_panel": "K_BACK_TO_PANEL",
            "k_back_to_agent": "K_BACK_TO_AGENT", "k_agent_to_back": "K_AGENT_TO_BACK",
            "daily_token_quota": "DAILY_TOKEN_QUOTA",
            "bind_state_ttl": "BIND_STATE_TTL", "bind_throttle_window": "BIND_THROTTLE_WINDOW",
            "notice_interval": "NOTICE_INTERVAL", "reconcile_interval": "RECONCILE_INTERVAL",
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
        raw_tq = os.getenv("TENANT_DAILY_TOKEN_QUOTA_JSON", "")
        if raw_tq:
            import json
            try:
                parsed = json.loads(raw_tq)
                if not isinstance(parsed, dict):
                    raise ValueError("not an object")
                s.tenant_daily_token_quotas = {str(k): int(v) for k, v in parsed.items()}
            except (ValueError, TypeError):
                log.warning("TENANT_DAILY_TOKEN_QUOTA_JSON is not a valid JSON object; ignoring")
        if "panel_public_url" not in kwargs:
            s.panel_public_url = os.getenv("HUB_PUBLIC_URL", "").rstrip("/") or s.panel_public_url
        devs = {DEV_K_FRONT_TO_BACK, DEV_K_BACK_TO_FRONT, DEV_K_PANEL_TO_BACK,
                DEV_K_BACK_TO_PANEL, DEV_K_BACK_TO_AGENT, "dev-only-agent-to-back-key"}
        if any(getattr(s, f) in devs for f in
               ("k_front_to_back", "k_back_to_front", "k_panel_to_back", "k_back_to_panel",
                "k_back_to_agent", "k_agent_to_back")):
            log.warning("using development default secrets; set K_*_TO_* keys before real use")
        return s