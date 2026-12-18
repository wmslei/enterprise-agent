import logging
import os
from dataclasses import dataclass

log = logging.getLogger("mock_internal")

_DEV_KEY = "dev-only-internal-to-core-key"
_DEV_SECRET = "dev-only-oauth-client-secret"


@dataclass
class Settings:
    db_path: str = "data/mock_internal.db"
    core_webhook_url: str = "http://localhost:8000"
    k_internal_to_core: str = _DEV_KEY
    oauth_client_id: str = "enterprise-agent-core"
    oauth_client_secret: str = _DEV_SECRET
    oauth_redirect_uri: str = "http://localhost:8000/oauth/callback"
    worker_enabled: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        d = cls()
        s = cls(
            db_path=os.getenv("MOCK_DB_PATH", d.db_path),
            core_webhook_url=os.getenv("CORE_WEBHOOK_URL", d.core_webhook_url).rstrip("/"),
            k_internal_to_core=os.getenv("K_INTERNAL_TO_CORE", d.k_internal_to_core),
            oauth_client_id=os.getenv("OAUTH_CLIENT_ID", d.oauth_client_id),
            oauth_client_secret=os.getenv("OAUTH_CLIENT_SECRET", d.oauth_client_secret),
            oauth_redirect_uri=os.getenv("OAUTH_REDIRECT_URI", d.oauth_redirect_uri),
        )
        if s.k_internal_to_core == _DEV_KEY or s.oauth_client_secret == _DEV_SECRET:
            log.warning("using development default secrets; set K_INTERNAL_TO_CORE / OAUTH_CLIENT_SECRET")
        return s
