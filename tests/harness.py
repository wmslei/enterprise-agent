"""Live five-service harness for contract and e2e tests (docs/13 split).

Starts agent_core (execution plane), gateway_back (business router),
control_plane (business layer), gateway-front (channel gateway),
mock_internal and the real uvicorn servers on ephemeral 127.0.0.1 ports,
with fresh temp databases and seeded internal data.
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
import gateway_back.config as back_config
import control_plane.config as hub_config
import mock_internal.config as internal_config
from mock_internal.auth.tokens import SCOPES as MI_SCOPES
from agent_core.app import create_app as create_agent_app
from gateway.app import create_app as create_gateway_app
from gateway_back.app import create_app as create_back_app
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
    back_url: str
    internal_url: str
    agent: object   # agent_core.config.Settings
    hub: object     # control_plane.config.Settings
    gateway: object    # gateway.config.Settings
    back: object       # gateway_back.config.Settings
    internal: object  # mock_internal.config.Settings
    tmpdir: str


class FourServices:
    """Context manager: spin up the five services, yield Services, tear down."""

    def __init__(self, tmpdir: str, *, seed_data: bool = True,
                 agent_overrides: dict | None = None, hub_overrides: dict | None = None,
                 back_overrides: dict | None = None, gateway_overrides: dict | None = None):
        self.tmpdir = tmpdir
        self.seed_data = seed_data
        self.agent_overrides = agent_overrides or {}
        self.hub_overrides = hub_overrides or {}
        self.back_overrides = back_overrides or {}
        self.gateway_overrides = gateway_overrides or {}
        self._servers: list[uvicorn.Server] = []
        self._threads: list[threading.Thread] = []
        self.services: Services | None = None

    def __enter__(self) -> Services:
        agent_port, hub_port, gateway_port, back_port, internal_port = (_free_port() for _ in range(5))
        agent_url = f"http://127.0.0.1:{agent_port}"
        hub_url = f"http://127.0.0.1:{hub_port}"
        gateway_url = f"http://127.0.0.1:{gateway_port}"
        back_url = f"http://127.0.0.1:{back_port}"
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
            "back_api_url": back_url,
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
            "agent_webhook": f"{back_url}/webhooks/agent",
            "mcp_servers_config": mcp_cfg,
            # job plane disabled by default: scenarios here predate docs/12 and
            # must not pick up create_job from a stray default-URL panel; the
            # jobs flow has its own e2e (tests/control_plane/test_jobs_e2e.py),
            # which writes its own jobs registry file. Pass
            # agent_overrides={"jobs_servers_config": <path>} to enable here.
            "jobs_servers_config": "",
            **self.agent_overrides,
        })
        back = back_config.Settings(**{
            "db_path": f"{self.tmpdir}/gateway_back.db",
            "front_api_url": gateway_url,
            "agent_api_url": agent_url,
            "panel_public_url": hub_url,
            "panel_webhook_url": f"{hub_url}/webhooks/back",
            **self.back_overrides,
        })
        gateway = gateway_config.Settings(**{
            "db_path": f"{self.tmpdir}/gateway.db",
            "back_webhook": f"{back_url}/webhooks/front",
            "back_api_url": back_url,
            **self.gateway_overrides,
        })
        # keep dev defaults consistent across services (per-direction keys, docs/06 §6)
        assert hub.k_to_agent == agent_config.DEV_K_TO_AGENT == agent.k_to_agent
        assert back.k_back_to_agent == agent.k_to_agent  # command-plane Bearer matches
        assert agent.k_agent_to_back == back.k_agent_to_back  # agent event webhook HMAC
        # MCP/jobs tokens live in the registry files (mcp_servers.json written
        # above; jobs_servers.json by the jobs e2e), not in agent Settings; the
        # hub verifies against its own k_agent_mcp / k_agent_jobs, so only the
        # hub side is asserted here.
        assert hub.k_agent_mcp == hub_config.DEV_K_AGENT_MCP
        assert hub.k_agent_jobs == hub_config.DEV_K_AGENT_JOBS
        assert hub.k_panel_to_back == back_config.DEV_K_PANEL_TO_BACK == back.k_panel_to_back
        assert hub.k_back_to_panel == back_config.DEV_K_BACK_TO_PANEL == back.k_back_to_panel
        assert gateway.k_front_to_back == back_config.DEV_K_FRONT_TO_BACK == back.k_front_to_back
        assert gateway.k_back_to_front == back_config.DEV_K_BACK_TO_FRONT == back.k_back_to_front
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
        self._start(back_port, create_back_app(back))
        self._start(agent_port, create_agent_app(agent))
        self._start(gateway_port, create_gateway_app(gateway))

        self.services = Services(agent_url=agent_url, hub_url=hub_url, gateway_url=gateway_url,
                                 back_url=back_url, internal_url=internal_url, agent=agent,
                                 hub=hub, gateway=gateway, back=back, internal=internal,
                                 tmpdir=self.tmpdir)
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


# Backwards-compatible aliases while tests migrate.
FiveServices = FourServices
ThreeServices = FourServices