import logging
import os
from dataclasses import dataclass, fields

log = logging.getLogger("agent_core")

# Development-only defaults, matching mock_internal's defaults. Always override outside local demos.
DEV_K_CONN = "dev-only-conn-to-core-key"
DEV_K_INTERNAL = "dev-only-internal-to-core-key"
DEV_K_CORE = "dev-only-core-to-conn-key"
DEV_OAUTH_SECRET = "dev-only-oauth-client-secret"
DEV_VAULT_KEY = "mH87HzzCddk5o-6BTT150en2DY3c33vNru4n8YY16d4="


@dataclass
class Settings:
    db_path: str = "data/agent_core.db"
    conn_api_url: str = "http://localhost:8002"
    internal_api_url: str = "http://localhost:8001"
    internal_public_url: str = ""  # browser-facing internal system URL; defaults to internal_api_url
    core_public_url: str = "http://localhost:8000"
    k_conn_to_core: str = DEV_K_CONN
    k_internal_to_core: str = DEV_K_INTERNAL
    k_core_to_conn: str = DEV_K_CORE
    oauth_client_id: str = "enterprise-agent-core"
    oauth_client_secret: str = DEV_OAUTH_SECRET
    oauth_redirect_uri: str = ""
    oauth_scopes: str = "profile approvals:read approvals:write docs:read"
    vault_key: str = DEV_VAULT_KEY
    llm_provider: str = "mock"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    run_max_steps: int = 8
    run_timeout: float = 120.0
    queue_max: int = 10
    pending_ttl: int = 1800
    session_max_chars: int = 30000
    approval_ai_summary: bool = False
    placeholder_delay: float = 3.0
    notice_interval: int = 600  # rate limit for "account unavailable" / reauth notices
    executing_retry_after: int = 30
    bind_pending_ttl: int = 1800
    bind_session_ttl: int = 600
    background: bool = True  # start background loops (outbox, maintenance)

    def __post_init__(self):
        self.core_public_url = self.core_public_url.rstrip("/")
        self.internal_api_url = self.internal_api_url.rstrip("/")
        self.conn_api_url = self.conn_api_url.rstrip("/")
        self.internal_public_url = (self.internal_public_url or self.internal_api_url).rstrip("/")
        self.oauth_redirect_uri = self.oauth_redirect_uri or f"{self.core_public_url}/oauth/callback"

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        env = {
            "db_path": "DB_PATH", "conn_api_url": "CONN_API_URL", "internal_api_url": "INTERNAL_API_URL",
            "internal_public_url": "INTERNAL_PUBLIC_URL", "core_public_url": "CORE_PUBLIC_URL",
            "k_conn_to_core": "K_CONN_TO_CORE", "k_internal_to_core": "K_INTERNAL_TO_CORE",
            "k_core_to_conn": "K_CORE_TO_CONN", "oauth_client_id": "OAUTH_CLIENT_ID",
            "oauth_client_secret": "OAUTH_CLIENT_SECRET", "oauth_redirect_uri": "OAUTH_REDIRECT_URI",
            "oauth_scopes": "OAUTH_SCOPES", "vault_key": "VAULT_KEY", "llm_provider": "LLM_PROVIDER",
            "llm_base_url": "LLM_BASE_URL", "llm_api_key": "LLM_API_KEY", "llm_model": "LLM_MODEL",
            "run_max_steps": "RUN_MAX_STEPS", "run_timeout": "RUN_TIMEOUT", "queue_max": "QUEUE_MAX",
            "pending_ttl": "PENDING_TTL", "session_max_chars": "SESSION_MAX_CHARS",
            "approval_ai_summary": "APPROVAL_AI_SUMMARY",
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
