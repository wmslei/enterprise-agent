"""Live four-service harness for contract and e2e tests (Phase A split).

Starts agent_core (execution plane), control_plane (business layer),
mock_internal and the gateway module as real uvicorn servers on ephemeral
127.0.0.1 ports, with fresh temp databases and seeded internal data.
Services talk over real HTTP, exactly as in production.
"""
import asyncio
import socket
import threading
import time
from dataclasses import dataclass

import uvicorn

import agent_core.config as agent_config
import gateway.config as gateway_config
import control_plane.config as hub_config
import mock_internal.config as internal_config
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
            internal_webhook=f"{hub_url}/webhooks/internal",
            oauth_redirect_uri=f"{hub_url}/oauth/callback",
        )
        hub = hub_config.Settings(**{
            "db_path": f"{self.tmpdir}/control_plane.db",
            "agent_api_url": agent_url,
            "gateway_api_url": gateway_url,
            "internal_api_url": internal_url,
            "hub_public_url": hub_url,
            **self.hub_overrides,
        })
        agent = agent_config.Settings(**{
            "db_path": f"{self.tmpdir}/agent_core.db",
            "agent_webhook": f"{hub_url}/webhooks/agent",
            "hub_mcp_url": f"{hub_url}/mcp",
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
        assert hub.k_agent_mcp == agent_config.DEV_K_AGENT_MCP == agent.k_agent_mcp
        assert hub.k_gateway_to_hub == gateway_config.DEV_K_GATEWAY_TO_HUB == gateway.k_gateway_to_hub
        assert hub.k_hub_to_gateway == gateway_config.DEV_K_HUB_TO_GATEWAY == gateway.k_hub_to_gateway
        assert hub.k_internal_to_hub == internal_config._DEV_KEY == internal.k_internal_to_hub
        assert hub.oauth_client_secret == internal_config._DEV_SECRET == internal.oauth_client_secret
        assert hub.oauth_client_id == internal.oauth_client_id == "enterprise-agent-hub"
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
