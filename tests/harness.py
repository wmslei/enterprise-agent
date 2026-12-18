"""Live three-service harness for contract and e2e tests.

Starts agent_core, mock_internal and the connection module as real uvicorn
servers on ephemeral 127.0.0.1 ports, with fresh temp databases and seeded
internal data. Services talk over real HTTP, exactly as in production.
"""
import asyncio
import socket
import threading
import time
from dataclasses import dataclass

import httpx
import uvicorn

import agent_core.config as core_config
import connection.config as conn_config
import mock_internal.config as internal_config
from agent_core.app import create_app as create_core_app
from connection.app import create_app as create_conn_app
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
    core_url: str
    internal_url: str
    conn_url: str
    core: object  # agent_core.config.Settings
    internal: object  # mock_internal.config.Settings
    conn: object  # connection.config.Settings
    tmpdir: str


class ThreeServices:
    """Context manager: spin up the three services, yield Services, tear down."""

    def __init__(self, tmpdir: str, *, seed_data: bool = True):
        self.tmpdir = tmpdir
        self.seed_data = seed_data
        self._servers: list[uvicorn.Server] = []
        self._threads: list[threading.Thread] = []
        self.services: Services | None = None

    def __enter__(self) -> Services:
        ports = [_free_port(), _free_port(), _free_port()]
        core_port, internal_port, conn_port = ports
        core_url = f"http://127.0.0.1:{core_port}"
        internal_url = f"http://127.0.0.1:{internal_port}"
        conn_url = f"http://127.0.0.1:{conn_port}"

        internal = internal_config.Settings(
            db_path=f"{self.tmpdir}/internal.db",
            core_webhook_url=core_url,
            oauth_redirect_uri=f"{core_url}/oauth/callback",
        )
        core = core_config.Settings(
            db_path=f"{self.tmpdir}/agent_core.db",
            conn_api_url=conn_url,
            internal_api_url=internal_url,
            internal_public_url=internal_url,
            core_public_url=core_url,
        )
        conn = conn_config.Settings(
            db_path=f"{self.tmpdir}/connection.db",
            core_webhook_url=core_url,
            core_public_url=core_url,
        )
        # keep dev defaults consistent across services
        assert core.k_conn_to_core == conn_config.DEV_K_CONN
        assert core.k_internal_to_core == internal_config._DEV_KEY
        assert core.oauth_client_secret == internal_config._DEV_SECRET

        if self.seed_data:
            asyncio.run(seed(internal))

        self._start(internal_port, create_internal_app(internal))
        self._start(core_port, create_core_app(core))
        self._start(conn_port, create_conn_app(conn))

        self.services = Services(core_url=core_url, internal_url=internal_url,
                                 conn_url=conn_url, core=core, internal=internal,
                                 conn=conn, tmpdir=self.tmpdir)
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