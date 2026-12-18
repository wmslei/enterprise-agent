import asyncio
import logging

import httpx

from agent_core import db
from agent_core.audit import Audit
from agent_core.clients.connection import ConnectionClient
from agent_core.clients.internal import InternalClient, OAuthClient
from agent_core.config import Settings
from agent_core.handlers import approvals as wf
from agent_core.handlers.dispatch import dispatch
from agent_core.identity.service import IdentityService
from agent_core.identity.vault import Vault
from agent_core.inbox import Inbox
from agent_core.llm.mock import MockLLM
from agent_core.outbox import Outbox
from agent_core.pending import PendingService
from agent_core.run.queue import RunManager
from agent_core.session import Session
from agent_core.tools.builtin import build_registry

log = logging.getLogger("agent_core")


def make_llm(s: Settings):
    if s.llm_provider == "mock":
        return MockLLM()
    if s.llm_provider != "openai_compat":
        raise ValueError(f"unknown LLM_PROVIDER: {s.llm_provider!r} (expected 'mock' or 'openai_compat')")
    missing = [name for name, val in (("LLM_API_KEY", s.llm_api_key), ("LLM_MODEL", s.llm_model)) if not val]
    if missing:
        raise ValueError("LLM_PROVIDER=openai_compat requires " + ", ".join(missing))
    from agent_core.llm.openai_compat import OpenAICompatLLM
    return OpenAICompatLLM(s.llm_base_url, s.llm_api_key, s.llm_model)


class Core:
    """Container wiring all services. Transports (HTTP clients, LLM) can be injected for tests."""

    def __init__(self, settings: Settings, conn, *, http: httpx.AsyncClient | None = None,
                 conn_http: httpx.AsyncClient | None = None, llm=None):
        self.s = settings
        self.conn = conn
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient(timeout=15)
        self.conn_http = conn_http or self.http
        self.audit = Audit(self.conn)
        self.oauth = OAuthClient(settings, self.http)
        self.vault = Vault(self.conn, settings, self.oauth, self.audit)
        self.internal = InternalClient(settings, self.vault, self.http)
        self.connection = ConnectionClient(settings, self.conn_http)
        self.identity = IdentityService(self.conn, settings, self.audit)
        self.outbox = Outbox(self.conn, self.connection, self.audit)
        self.pending = PendingService(self.conn, settings, self.audit)
        self.session = Session(self.conn, settings.session_max_chars)
        self.llm = llm or make_llm(settings)
        self.tools = build_registry()
        self.runs = RunManager(self)
        self.inbox = Inbox(self.conn, self.audit, lambda row, data: dispatch(self, row, data))
        self._bg: list[asyncio.Task] = []

    @classmethod
    async def create(cls, settings: Settings, **kwargs) -> "Core":
        """Async factory: opens the database then wires services."""
        conn = kwargs.pop("conn", None) or await db.connect(settings.db_path)
        return cls(settings, conn, **kwargs)

    async def close(self) -> None:
        await self.conn.close()

    # --- messaging helpers ----------------------------------------------------------

    async def reply(self, uid: str, text: str, context: dict | None = None) -> str:
        return await self.outbox.send(uid, {"type": "text", "text": text}, context,
                                      mode="reply" if context else "push")

    async def notify_reauth(self, uid: str, force: bool = False) -> None:
        if not force and not await self.identity.should_notify(uid, "reauth"):
            return
        ticket = await self.identity.create_bind_session("reauth", agent_user_id=uid)
        link = f"{self.s.core_public_url}/oauth/reauth?ticket={ticket}"
        await self.audit.write(uid, "core", "identity.reauth_requested")
        await self.reply(uid, f"你的内部系统授权已失效，请点击链接重新授权：{link}")

    # --- lifecycle ------------------------------------------------------------------

    async def maintenance_once(self) -> None:
        await wf.expire_due(self)
        await wf.recover_executing(self)
        await self.vault.cleanup_pending()

    async def _maintenance_loop(self) -> None:
        while True:
            try:
                await self.maintenance_once()
            except Exception:
                log.exception("maintenance failed")
            await asyncio.sleep(5)

    async def start(self) -> None:
        await self.runs.interrupt_stale()
        await self.inbox.recover()
        if self.s.background:
            self._bg = [asyncio.create_task(self.outbox.run_forever()),
                        asyncio.create_task(self._maintenance_loop())]

    async def stop(self) -> None:
        for t in self._bg:
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        await self.runs.shutdown()
        await self.inbox.shutdown()
        if self._owns_http:
            await self.http.aclose()
        await self.conn.close()
