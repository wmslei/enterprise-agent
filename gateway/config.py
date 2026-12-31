import logging
import os
from dataclasses import dataclass, fields

log = logging.getLogger("gateway")

# Development-only defaults, matching the peers' per-direction keys (docs/13 §5.1).
# Always override outside local demos.
DEV_K_FRONT_TO_BACK = "dev-only-front-to-back-key"
DEV_K_BACK_TO_FRONT = "dev-only-back-to-front-key"


@dataclass
class Settings:
    db_path: str = "data/gateway.db"
    back_webhook: str = "http://localhost:8004/webhooks/front"  # full URL, posted as-is
    k_front_to_back: str = DEV_K_FRONT_TO_BACK  # outbound HMAC (front -> back)
    k_back_to_front: str = DEV_K_BACK_TO_FRONT  # inbound HMAC verify (back -> front ops API)
    chat_allow_register: bool = True
    chat_token_ttl: int = 12 * 3600
    chat_max_text: int = 16 * 1024
    rate_per_min: int = 20
    rate_burst: int = 5
    chat_static_dir: str = ""  # serve built web client from here at "/" (docs/04 §4.4); empty = disabled
    background: bool = True  # start background loops (outbox worker)
    # Feishu channel (docs/architecture.md §5): enabled when both are set.
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    # Tenant per channel app (docs/14 T1): one adapter = one company = one tenant.
    feishu_tenant_id: str = "default"
    chat_tenant_id: str = "default"

    def __post_init__(self):
        self.back_webhook = self.back_webhook.rstrip("/")

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        env = {
            "db_path": "DB_PATH", "back_webhook": "BACK_WEBHOOK",
            "k_front_to_back": "K_FRONT_TO_BACK",
            "k_back_to_front": "K_BACK_TO_FRONT", "chat_allow_register": "CHAT_ALLOW_REGISTER",
            "chat_token_ttl": "CHAT_TOKEN_TTL", "chat_static_dir": "CHAT_STATIC_DIR",
            "feishu_app_id": "FEISHU_APP_ID", "feishu_app_secret": "FEISHU_APP_SECRET",
            "feishu_tenant_id": "FEISHU_TENANT_ID", "chat_tenant_id": "CHAT_TENANT_ID",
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
        if DEV_K_FRONT_TO_BACK == s.k_front_to_back or DEV_K_BACK_TO_FRONT == s.k_back_to_front:
            log.warning("using development default secrets; set K_FRONT_TO_BACK / K_BACK_TO_FRONT before real use")
        return s