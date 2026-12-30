import asyncio
import logging

import httpx

from agent_core import db
from agent_core.config import Settings
from agent_core.events.emitter import Emitter
from agent_core.events.store import EventStore
from agent_core.jobs.manager import JobManager
from agent_core.jobs.plane import JobPlane
from agent_core.mcp.plane import ToolPlane
from agent_core.run.queue import RunManager
from agent_core.session import Session
from agent_core.tools.builtin import build_registry

log = logging.getLogger("agent_core")


def make_llm(s: Settings):
    if s.llm_provider == "mock":
        from agent_core.llm.mock import MockLLM
        return MockLLM()
    if s.llm_provider != "openai_compat":
        raise ValueError(f"unknown LLM_PROVIDER: {s.llm_provider!r} (expected 'mock' or 'openai_compat')")
    missing = [name for name, val in (("LLM_API_KEY", s.llm_api_key), ("LLM_MODEL", s.llm_model)) if not val]
    if missing:
        raise ValueError("LLM_PROVIDER=openai_compat requires " + ", ".join(missing))
    from agent_core.llm.openai_compat import OpenAICompatLLM
    return OpenAICompatLLM(s.llm_base_url, s.llm_api_key, s.llm_model, s.llm_temperature)


class Agent:
    """Pure execution plane container: session store + run queue + run loop + event emitter.

    No user concept, no credentials, no direct contact with gateway or internal systems.
    """

    def __init__(self, settings: Settings, conn, *, http: httpx.AsyncClient | None = None, llm=None):
        self.s = settings
        self.conn = conn
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient(timeout=15)
        self.session = Session(self.conn, settings.session_max_chars)
        self.llm = llm or make_llm(settings)
        self.tools = build_registry()
        self.plane = ToolPlane(settings.mcp_servers_config, settings.mcp_refresh_interval)
        self.job_plane = JobPlane(settings.jobs_servers_config, settings.jobs_refresh_interval)
        self.runs = RunManager(self)
        self.jobs = JobManager(self)
        self.events = EventStore(self.conn)
        self.emitter = Emitter(settings, self.conn, self.http)
        self._bg: list[asyncio.Task] = []

    @classmethod
    async def create(cls, settings: Settings, **kwargs) -> "Agent":
        conn = kwargs.pop("conn", None) or await db.connect(settings.db_path)
        return cls(settings, conn, **kwargs)

    async def close(self) -> None:
        await self.conn.close()

    async def start(self) -> None:
        await self.runs.interrupt_stale()
        await self.jobs.recover()  # before recover_queued: fail orphaned subagent jobs/runs (§8.4)
        await self.runs.recover_queued()
        await self.jobs.start()
        if self.s.background:
            self._bg = [asyncio.create_task(self.emitter.run_forever())]
            self.plane.start()  # periodic MCP registry refresh (docs/07 §5.1)
            self.job_plane.start()  # periodic job registry refresh (docs/12 §7.1)

    async def stop(self) -> None:
        await self.plane.stop()
        await self.job_plane.stop()
        await self.jobs.stop()
        for t in self._bg:
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        await self.runs.shutdown()
        if self._owns_http:
            await self.http.aclose()
        await self.conn.close()
