"""Container wiring all control-plane services (mirrors the old agent_core/core.py pattern)."""

import asyncio
import logging

import httpx

from control_plane import db
from control_plane.agent_client import AgentClient
from control_plane.approvals import service as approvals
from control_plane import consumers, inbound
from control_plane.audit import Audit
from control_plane.gateway_client import GatewayClient
from control_plane.config import Settings
from control_plane.identity.service import IdentityService
from control_plane.identity.vault import Vault
from control_plane.inbox import Inbox
from control_plane.systems.client import OAuthClient, SystemRegistry
from control_plane.lifecycle import on_binding_removed, on_disabled, on_enabled
from control_plane.mcp_server.resolve import Resolver
from control_plane.outbox import Outbox
from control_plane.pending import PendingService
from control_plane.reconcile import Reconciler
from control_plane.sessions import Sessions
from control_plane.usage import UsageService

log = logging.getLogger("control_plane")


class Hub:
    """Business-layer container: identity, vault, HITL, inbound routing, event consumption."""

    def __init__(self, settings: Settings, conn, *, http: httpx.AsyncClient | None = None,
                 agent_http: httpx.AsyncClient | None = None):
        self.s = settings
        self.conn = conn
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient(timeout=15)
        self.agent_http = agent_http or self.http
        self.audit = Audit(self.conn)
        self.oauth = {key: OAuthClient(cfg, settings.oauth_redirect_uri, self.http)
                      for key, cfg in settings.systems.items()}
        self.vault = Vault(self.conn, settings, self.oauth, self.audit)
        self.systems = SystemRegistry(settings, self.vault, self.http)
        self.gateway_client = GatewayClient(settings, self.http)
        self.identity = IdentityService(self.conn, settings, self.audit)
        self.outbox = Outbox(self.conn, self.gateway_client, self.audit)
        self.pending = PendingService(self.conn, settings, self.audit)
        self.sessions = Sessions(self.conn, self)
        self.usage = UsageService(self.conn, settings)
        self.mcp_resolver = Resolver(self)
        self.agent = AgentClient(settings, self.agent_http)
        self.inbox = Inbox(self.conn, self.audit, lambda row, data: self._dispatch(row, data))
        self.reconciler = Reconciler(self)
        self._bg: list[asyncio.Task] = []

    @classmethod
    async def create(cls, settings: Settings, **kwargs) -> "Hub":
        conn = kwargs.pop("conn", None) or await db.connect(settings.db_path)
        return cls(settings, conn, **kwargs)

    # --- messaging helpers ----------------------------------------------------------

    async def reply(self, uid: str, text: str, context: dict | None = None) -> str:
        return await self.outbox.send(uid, {"type": "text", "text": text}, context,
                                      mode="reply" if context else "push")

    async def notify_reauth(self, uid: str, system: str, force: bool = False) -> None:
        if not force and not await self.identity.should_notify(uid, "reauth"):
            return
        ticket = await self.identity.create_ticket("reauth", system, agent_user_id=uid)
        link = f"{self.s.hub_public_url}/oauth/reauth?ticket={ticket}"
        await self.audit.write(uid, "hub", "identity.reauth_requested", None, {"system": system})
        await self.reply(uid, f"你的内部系统授权已失效，请点击链接重新授权：{link}")

    async def notify_bind(self, uid: str, system: str) -> None:
        """On-demand additional-system bind (docs/10 §7): triggered by -32002."""
        kind = f"bind_required_{system}"
        if not await self.identity.should_notify(uid, kind):
            return
        ticket = await self.identity.create_ticket("bind", system, agent_user_id=uid)
        link = f"{self.s.hub_public_url}/oauth/bind?ticket={ticket}"
        display = self.s.systems[system].display_name
        await self.audit.write(uid, "hub", "identity.bind_requested", None, {"system": system})
        await self.reply(uid, f"使用{display}还需要一次授权，请点击链接完成：{link}")

    # --- event dispatch (inbox consumer) ----------------------------------------------

    async def _dispatch(self, row, data: dict) -> None:
        uid = row["agent_user_id"]
        t = row["type"]
        source = row["source"]
        if source == "gateway":
            if t == "message.received":
                await inbound.on_message(self, row, data)
            elif t == "action.invoked":
                await approvals.on_action(self, uid, data)
            elif t == "binding.removed":
                await on_binding_removed(self, uid, data)
        elif source in self.s.systems:
            # system events; the webhook layer already filtered by SYSTEM_EVENTS registry
            if t == "approval.created":
                await approvals.on_created(self, uid, data)
            elif t == "approval.changed":
                await approvals.on_changed(self, uid, data)
            elif t == "user.disabled":
                await on_disabled(self, uid)
            elif t == "user.enabled":
                await on_enabled(self, uid)
        elif source == "agent":
            await consumers.on_agent_event(self, row, data)

    # --- lifecycle ------------------------------------------------------------------

    async def maintenance_once(self) -> None:
        await approvals.expire_due(self)
        await approvals.recover_executing(self)
        await self.vault.cleanup_pending()

    async def _maintenance_loop(self) -> None:
        while True:
            try:
                await self.maintenance_once()
            except Exception:
                log.exception("maintenance failed")
            await asyncio.sleep(5)

    async def start(self) -> None:
        await self.inbox.recover()
        if self.s.background:
            self._bg = [asyncio.create_task(self.outbox.run_forever()),
                        asyncio.create_task(self._maintenance_loop())]
            await self.reconciler.start()

    async def stop(self) -> None:
        await self.reconciler.stop()
        for t in self._bg:
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        await self.inbox.shutdown()
        if self._owns_http:
            await self.http.aclose()
        await self.conn.close()