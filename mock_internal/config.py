import logging
import os
from dataclasses import dataclass

log = logging.getLogger("mock_internal")

_DEV_KEY = "dev-only-internal-to-hub-key"
_DEV_SECRET = "dev-only-oauth-client-secret"


@dataclass
class Settings:
    db_path: str = "data/mock_internal.db"
    internal_webhook: str = "http://localhost:8003/webhooks/internal"  # full URL, posted as-is
    k_internal_to_hub: str = _DEV_KEY
    oauth_client_id: str = "enterprise-agent-hub"
    oauth_client_secret: str = _DEV_SECRET
    oauth_redirect_uri: str = "http://localhost:8003/oauth/callback"
    worker_enabled: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        d = cls()
        s = cls(
            db_path=os.getenv("MOCK_DB_PATH", d.db_path),
            internal_webhook=os.getenv("INTERNAL_WEBHOOK", d.internal_webhook).rstrip("/"),
            k_internal_to_hub=os.getenv("K_INTERNAL_TO_HUB", d.k_internal_to_hub),
            oauth_client_id=os.getenv("OAUTH_CLIENT_ID", d.oauth_client_id),
            oauth_client_secret=os.getenv("OAUTH_CLIENT_SECRET", d.oauth_client_secret),
            oauth_redirect_uri=os.getenv("OAUTH_REDIRECT_URI", d.oauth_redirect_uri),
        )
        if s.k_internal_to_hub == _DEV_KEY or s.oauth_client_secret == _DEV_SECRET:
            log.warning("using development default secrets; set K_INTERNAL_TO_HUB / OAUTH_CLIENT_SECRET")
        return s
