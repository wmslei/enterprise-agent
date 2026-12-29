import logging
import os
from dataclasses import dataclass, fields

log = logging.getLogger("agent_core")

# Development-only defaults. Always override outside local demos.
# Key naming per docs/06 §6: per-direction secrets.
DEV_K_TO_AGENT = "dev-only-to-agent-key"
DEV_K_AGENT_TO_HUB = "dev-only-agent-to-hub-key"
DEV_K_AGENT_MCP = "dev-only-agent-to-hub-mcp-key"


@dataclass
class Settings:
    db_path: str = "data/agent_core.db"
    agent_webhook: str = "http://localhost:8003/webhooks/agent"  # full URL, posted as-is
    hub_mcp_url: str = "http://localhost:8003/mcp"  # control-plane MCP server
    hub_jobs_url: str = "http://localhost:8003/jobs"  # control-plane job router (docs/12 §7.1)
    k_to_agent: str = DEV_K_TO_AGENT          # inbound Bearer on the command plane
    k_agent_to_hub: str = DEV_K_AGENT_TO_HUB  # event webhook HMAC
    k_agent_mcp: str = DEV_K_AGENT_MCP        # agent -> control plane MCP (Bearer)
    llm_provider: str = "mock"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    run_max_steps: int = 8
    run_timeout: float = 120.0
    heartbeat_interval: float = 25.0  # run.heartbeat cadence during a run (docs/07 §4.1: idle >=25s)
    queue_max: int = 3
    session_max_chars: int = 30000
    job_poll_interval: float = 5.0            # external job polling cadence (docs/12 §8.1)
    job_max_poll_duration: float = 3600.0     # poll budget per job; exceeded -> failed
    job_max_consecutive_errors: int = 5       # poll failures are not job failures until this cap
    subagent_timeout: float = 600.0           # budget for detached subagent runs (docs/12 §8.4)
    max_concurrent_subagent_jobs: int = 2     # concurrent detached subagents; excess waits as 'submitted'
    max_concurrent_delegates: int = 2         # cap on concurrent delegate calls within one batch (docs/12 §2.2)
    background: bool = True  # start background loops (event emitter, job poller)

    def __post_init__(self):
        self.agent_webhook = self.agent_webhook.rstrip("/")
        self.hub_mcp_url = self.hub_mcp_url.rstrip("/")
        self.hub_jobs_url = self.hub_jobs_url.rstrip("/")

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        env = {
            "db_path": "DB_PATH", "agent_webhook": "AGENT_WEBHOOK",
            "hub_mcp_url": "HUB_MCP_URL", "hub_jobs_url": "HUB_JOBS_URL",
            "k_to_agent": "K_TO_AGENT",
            "k_agent_to_hub": "K_AGENT_TO_HUB", "k_agent_mcp": "K_AGENT_MCP",
            "llm_provider": "LLM_PROVIDER", "llm_base_url": "LLM_BASE_URL",
            "llm_api_key": "LLM_API_KEY", "llm_model": "LLM_MODEL",
            "run_max_steps": "RUN_MAX_STEPS", "run_timeout": "RUN_TIMEOUT",
            "queue_max": "QUEUE_MAX", "session_max_chars": "SESSION_MAX_CHARS",
            "heartbeat_interval": "HEARTBEAT_INTERVAL",
            "job_poll_interval": "JOB_POLL_INTERVAL",
            "job_max_poll_duration": "JOB_MAX_POLL_DURATION",
            "job_max_consecutive_errors": "JOB_MAX_CONSECUTIVE_ERRORS",
            "subagent_timeout": "SUBAGENT_TIMEOUT",
            "max_concurrent_subagent_jobs": "MAX_CONCURRENT_SUBAGENT_JOBS",
            "max_concurrent_delegates": "MAX_CONCURRENT_DELEGATES",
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
        if s.k_to_agent == DEV_K_TO_AGENT or s.k_agent_to_hub == DEV_K_AGENT_TO_HUB:
            log.warning("using development default keys; set K_TO_AGENT / K_AGENT_TO_HUB before real use")
        return s
