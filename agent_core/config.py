import logging
import os
from dataclasses import dataclass, fields
from pathlib import Path

log = logging.getLogger("agent_core")

# Development-only defaults. Always override outside local demos.
# Key naming per docs/06 §6: per-direction secrets.
DEV_K_TO_AGENT = "dev-only-to-agent-key"
DEV_K_AGENT_TO_BACK = "dev-only-agent-to-back-key"

# Neither tool plane has an env fallback: the MCP servers and the job servers
# each come from one JSON registry file (docs/07 §5.1, docs/12 §7.1). Repo-root
# defaults; see mcp_servers.example.json / jobs_servers.example.json.
_DEFAULT_MCP_SERVERS_CONFIG = str(Path(__file__).resolve().parents[1] / "config" / "mcp_servers.json")
_DEFAULT_JOBS_SERVERS_CONFIG = str(Path(__file__).resolve().parents[1] / "config" / "jobs_servers.json")


@dataclass
class Settings:
    db_path: str = "data/agent_core.db"
    agent_webhook: str = "http://localhost:8004/webhooks/agent"  # gateway-back, full URL posted as-is
    mcp_servers_config: str = _DEFAULT_MCP_SERVERS_CONFIG  # MCP registry file; "" disables the MCP plane
    mcp_refresh_interval: float = 60.0  # periodic re-read of the MCP registry (docs/07 §5.1)
    jobs_servers_config: str = _DEFAULT_JOBS_SERVERS_CONFIG  # job registry file; "" disables the job plane
    jobs_refresh_interval: float = 60.0  # periodic re-read of the job registry (docs/12 §7.1)
    k_to_agent: str = DEV_K_TO_AGENT          # inbound Bearer on the command plane
    k_agent_to_back: str = DEV_K_AGENT_TO_BACK  # event webhook HMAC (docs/13 §5.3)
    llm_provider: str = "mock"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_temperature: str = ""  # parsed to float|None in __post_init__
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
    max_concurrent_delegates: int = 3         # cap on concurrent delegate calls within one batch (docs/12 §2.2)
    background: bool = True  # start background loops (event emitter, job poller)

    def __post_init__(self):
        self.agent_webhook = self.agent_webhook.rstrip("/")
        self.llm_temperature = float(self.llm_temperature) if self.llm_temperature else None

    @classmethod
    def from_env(cls) -> "Settings":
        from common.env import load_env
        load_env()
        env = {
            "db_path": "DB_PATH", "agent_webhook": "AGENT_WEBHOOK",
            "mcp_servers_config": "MCP_SERVERS_CONFIG", "mcp_refresh_interval": "MCP_REFRESH_INTERVAL",
            "jobs_servers_config": "JOBS_SERVERS_CONFIG", "jobs_refresh_interval": "JOBS_REFRESH_INTERVAL",
            "k_to_agent": "K_TO_AGENT",
            "k_agent_to_back": "K_AGENT_TO_BACK",
            "llm_provider": "LLM_PROVIDER", "llm_base_url": "LLM_BASE_URL",
            "llm_api_key": "LLM_API_KEY", "llm_model": "LLM_MODEL",
            "llm_temperature": "LLM_TEMPERATURE",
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
        if s.k_to_agent == DEV_K_TO_AGENT or s.k_agent_to_back == DEV_K_AGENT_TO_BACK:
            log.warning("using development default keys; set K_TO_AGENT / K_AGENT_TO_BACK before real use")
        return s
