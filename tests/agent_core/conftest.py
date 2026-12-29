"""Fixtures for agent_core (pure execution plane) tests.

The agent has no user/credential concepts. Tests either drive it directly via
RunManager, or through the HTTP command plane with a Bearer-authed TestClient.
"""

import time

import pytest
from fastapi.testclient import TestClient

from agent_core.app import create_app
from agent_core.config import Settings
from agent_core.core import Agent
from agent_core.llm.mock import MockLLM


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(tmp_path):
    # mcp_servers_config="" disables the MCP plane and jobs_servers_config=""
    # the job plane (no registry file read): these tests exercise the execution
    # plane alone; MCP/job behavior has its own tests (test_mcp_host.py,
    # test_tool_router.py, test_mcp_plane.py, test_jobs.py).
    return Settings(db_path=str(tmp_path / "agent.db"), background=False,
                    mcp_servers_config="", jobs_servers_config="")


@pytest.fixture
async def agent(settings):
    a = await Agent.create(settings, llm=MockLLM())
    yield a
    await a.stop()  # idempotent; the client fixture's lifespan may have stopped it already


@pytest.fixture
async def client(agent):
    with TestClient(create_app(agent=agent)) as c:
        c.headers.update({"Authorization": f"Bearer {agent.s.k_to_agent}"})
        yield c


@pytest.fixture
def advance(monkeypatch):
    from common import clock

    offset = {"v": 0.0}
    monkeypatch.setattr(clock, "now", lambda: time.time() + offset["v"])

    def _advance(seconds: float) -> None:
        offset["v"] += seconds

    return _advance
