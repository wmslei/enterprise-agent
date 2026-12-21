import logging
import os
from dataclasses import dataclass, fields

log = logging.getLogger("connection")

# Development-only defaults, matching the control plane's per-direction keys
# (docs/06 §6). Always override outside local demos.
DEV_K_CONN_TO_HUB = "dev-only-conn-to-hub-key"
DEV_K_HUB_TO_CONN = "dev-only-hub-to-conn-key"


@dataclass
class Settings:
    db_path: str = "data/connection.db"
    connection_webhook: str = "http://localhost:8003/webhooks/connection"  # full URL, posted as-is
    hub_public_url: str = "http://localhost:8003"  # browser-facing control plane URL, used in binding links
    k_conn_to_hub: str = DEV_K_CONN_TO_HUB  # outbound HMAC (connection -> control plane)
    k_hub_to_conn: str = DEV_K_HUB_TO_CONN   # inbound HMAC verify (control plane -> connection)
    chat_allow_register: bool = True
    chat_token_ttl: int = 12 * 3600
    chat_max_text: int = 16 * 1024
    bind_state_ttl: int = 600  # binding state lives 10 minutes
    bind_throttle_window: int = 60  # at most 1 binding link per identity per window
    rate_per_min: int = 20
    rate_burst: int = 5
    chat_static_dir: str = ""  # serve built web client from here at "/" (docs/04 §4.4); empty = disabled
    background: bool = True  # start background loops (hub outbox worker)

    def __post_init__(self):
        self.connection_webhook = self.connection_webhook.rstrip("/")
        self.hub_public_url = self.hub_public_url.rstrip("/")

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        env = {
            "db_path": "DB_PATH", "connection_webhook": "CONNECTION_WEBHOOK",
            "hub_public_url": "HUB_PUBLIC_URL", "k_conn_to_hub": "K_CONN_TO_HUB",
            "k_hub_to_conn": "K_HUB_TO_CONN", "chat_allow_register": "CHAT_ALLOW_REGISTER",
            "chat_token_ttl": "CHAT_TOKEN_TTL", "bind_state_ttl": "BIND_STATE_TTL",
            "chat_static_dir": "CHAT_STATIC_DIR",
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
        if DEV_K_CONN_TO_HUB == s.k_conn_to_hub or DEV_K_HUB_TO_CONN == s.k_hub_to_conn:
            log.warning("using development default secrets; set K_CONN_TO_HUB / K_HUB_TO_CONN before real use")
        return s