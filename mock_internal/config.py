import logging
import os
from dataclasses import dataclass

log = logging.getLogger("mock_internal")

# Two logical systems in one process (docs/10 §4): path-prefix namespaced.
SYSTEMS = ("oa", "hr")
DEMO_PASSWORD = "ChangeMe123!"  # seed/demo password, shown on the login page
SYSTEM_CLIENT_IDS = {"oa": "enterprise-agent-hub-oa", "hr": "enterprise-agent-hub-hr"}
SYSTEM_CLIENT_SECRETS = {"oa": "dev-only-oa-client-secret", "hr": "dev-only-hr-client-secret"}
SYSTEM_WEBHOOK_SECRETS = {"oa": "dev-only-oa-to-hub-key", "hr": "dev-only-hr-to-hub-key"}


@dataclass
class Settings:
    db_path: str = "data/mock_internal.db"
    webhook_base: str = "http://localhost:8003/webhooks/systems"  # + /{system}, posted per system
    oauth_redirect_uri: str = "http://localhost:8003/oauth/callback"
    worker_enabled: bool = True
    jobs_webhook_url: str = ""      # when set, settle+push task callbacks (docs/12 §7.4)
    jobs_webhook_secret: str = "dev-only-hub-webhook-key"

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        d = cls()
        s = cls(
            db_path=os.getenv("MOCK_DB_PATH", d.db_path),
            webhook_base=os.getenv("MOCK_WEBHOOK_BASE", d.webhook_base).rstrip("/"),
            oauth_redirect_uri=os.getenv("OAUTH_REDIRECT_URI", d.oauth_redirect_uri),
            jobs_webhook_url=os.getenv("MOCK_JOBS_WEBHOOK_URL", "").rstrip("/"),
            jobs_webhook_secret=os.getenv("MOCK_JOBS_WEBHOOK_SECRET", d.jobs_webhook_secret),
        )
        if any(v == "dev-only-oa-client-secret" for v in SYSTEM_CLIENT_SECRETS.values()):
            log.warning("using development default client secrets; real deployments must not reuse mock secrets")
        return s
