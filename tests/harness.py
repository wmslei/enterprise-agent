"""Live four-service harness for contract and e2e tests (Phase A split).

Starts agent_core (execution plane), control_plane (business layer),
mock_internal and the gateway module as real uvicorn servers on ephemeral
127.0.0.1 ports, with fresh temp databases and seeded internal data.
Services talk over real HTTP, exactly as in production.
"""
import asyncio
import json
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import uvicorn

import agent_core.config as agent_config
import gateway.config as gateway_config
import control_plane.config as hub_config
import mock_internal.config as internal_config
from mock_internal.auth.tokens import SCOPES as MI_SCOPES
from agent_core.app import create_app as create_agent_app
from gateway.app import create_app as create_gateway_app
from control_plane.app import create_app as create_hub_app
from mock_internal.app import create_app as create_internal_app
from mock_internal.seed import PASSWORD, seed


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise RuntimeError(f"server on port {port} did not become ready")


@dataclass
class Services:
    agent_url: str
    hub_url: str
    gateway_url: str
    internal_url: str
    agent: object   # agent_core.config.Settings
    hub: object     # control_plane.config.Settings
    gateway: object    # gateway.config.Settings
    internal: object  # mock_internal.config.Settings
    tmpdir: str


class FourServices:
    """Context manager: spin up the four services, yield Services, tear down."""

    def __init__(self, tmpdir: str, *, seed_data: bool = True,
                 agent_overrides: dict | None = None, hub_overrides: dict | None = None):
        self.tmpdir = tmpdir
        self.seed_data = seed_data
        self.agent_overrides = agent_overrides or {}
        self.hub_overrides = hub_overrides or {}
        self._servers: list[uvicorn.Server] = []
        self._threads: list[threading.Thread] = []
        self.services: Services | None = None

    def __enter__(self) -> Services:
        agent_port, hub_port, gateway_port, internal_port = (_free_port() for _ in range(4))
        agent_url = f"http://127.0.0.1:{agent_port}"
        hub_url = f"http://127.0.0.1:{hub_port}"
        gateway_url = f"http://127.0.0.1:{gateway_port}"
        internal_url = f"http://127.0.0.1:{internal_port}"

        internal = internal_config.Settings(
            db_path=f"{self.tmpdir}/internal.db",
            oauth_redirect_uri=f"{hub_url}/oauth/callback",
            webhook_base=f"{hub_url}/webhooks/systems",
        )
        systems = {key: hub_config.SystemConfig(
            key=key, display_name=f"{key.upper()} 系统", api_url=f"{internal_url}/{key}",
            client_id=internal_config.SYSTEM_CLIENT_IDS[key],
            client_secret=internal_config.SYSTEM_CLIENT_SECRETS[key],
            webhook_secret=internal_config.SYSTEM_WEBHOOK_SECRETS[key],
            scopes=" ".join(MI_SCOPES[key]),
        ) for key in internal_config.SYSTEMS}
        hub = hub_config.Settings(**{
            "db_path": f"{self.tmpdir}/control_plane.db",
            "agent_api_url": agent_url,
            "gateway_api_url": gateway_url,
            "hub_public_url": hub_url,
            "systems": systems,
            # e2e flows are OA-centric; the hr default is covered by dedicated tests
            "default_bind_system": "oa",
            **self.hub_overrides,
        })
        # the agent's tool plane is fully file-driven (docs/07 §5.1): write a
        # registry pointing at this hub's MCP server with the hub-side token
        mcp_cfg = f"{self.tmpdir}/mcp_servers.json"
        Path(mcp_cfg).write_text(json.dumps({"servers": [
            {"name": "hub", "auth": "session",
             "url": f"{hub_url}/mcp", "token": hub.k_agent_mcp}]}), encoding="utf-8")
        agent = agent_config.Settings(**{
            "db_path": f"{self.tmpdir}/agent_core.db",
            "agent_webhook": f"{hub_url}/webhooks/agent",
            "mcp_servers_config": mcp_cfg,
            # job plane disabled by default: scenarios here predate docs/12 and
            # must not pick up create_job from a stray default-URL panel; the
            # jobs flow has its own e2e (tests/control_plane/test_jobs_e2e.py),
            # which writes its own jobs registry file. Pass
            # agent_overrides={"jobs_servers_config": <path>} to enable here.
            "jobs_servers_config": "",
            **self.agent_overrides,
        })
        gateway = gateway_config.Settings(
            db_path=f"{self.tmpdir}/gateway.db",
            gateway_webhook=f"{hub_url}/webhooks/gateway",
            hub_public_url=hub_url,
        )
        # keep dev defaults consistent across services (per-direction keys, docs/06 §6)
        assert hub.k_to_agent == agent_config.DEV_K_TO_AGENT == agent.k_to_agent
        assert hub.k_agent_to_hub == agent_config.DEV_K_AGENT_TO_HUB == agent.k_agent_to_hub
        # MCP/jobs tokens live in the registry files (mcp_servers.json written
        # above; jobs_servers.json by the jobs e2e), not in agent Settings; the
        # hub verifies against its own k_agent_mcp / k_agent_jobs, so only the
        # hub side is asserted here.
        assert hub.k_agent_mcp == hub_config.DEV_K_AGENT_MCP
        assert hub.k_agent_jobs == hub_config.DEV_K_AGENT_JOBS
        assert hub.k_gateway_to_hub == gateway_config.DEV_K_GATEWAY_TO_HUB == gateway.k_gateway_to_hub
        assert hub.k_hub_to_gateway == gateway_config.DEV_K_HUB_TO_GATEWAY == gateway.k_hub_to_gateway
        for key, cfg in hub.systems.items():  # per-system oauth + webhook secrets match the mock
            assert cfg.client_id == internal_config.SYSTEM_CLIENT_IDS[key]
            assert cfg.client_secret == internal_config.SYSTEM_CLIENT_SECRETS[key]
            assert cfg.webhook_secret == internal_config.SYSTEM_WEBHOOK_SECRETS[key]
            assert cfg.api_url == f"{internal_url}/{key}"  # namespace prefix lives in the base URL
        assert hub.oauth_redirect_uri == f"{hub_url}/oauth/callback" == internal.oauth_redirect_uri

        if self.seed_data:
            asyncio.run(seed(internal))

        self._start(internal_port, create_internal_app(internal))
        self._start(hub_port, create_hub_app(hub))
        self._start(agent_port, create_agent_app(agent))
        self._start(gateway_port, create_gateway_app(gateway))

        self.services = Services(agent_url=agent_url, hub_url=hub_url, gateway_url=gateway_url,
                                 internal_url=internal_url, agent=agent, hub=hub, gateway=gateway,
                                 internal=internal, tmpdir=self.tmpdir)
        return self.services

    def _start(self, port: int, app) -> None:
        import os
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                               log_level=os.getenv("HARNESS_LOG_LEVEL", "warning")))
        self._servers.append(server)
        t = threading.Thread(target=server.run, daemon=True)
        self._threads.append(t)
        t.start()
        _wait_ready(port)

    def __exit__(self, *exc) -> None:
        for server in self._servers:
            server.should_exit = True
        for t in self._threads:
            t.join(timeout=10)
        self._servers.clear()
        self._threads.clear()


# Backwards-compatible alias while tests migrate.
ThreeServices = FourServices
