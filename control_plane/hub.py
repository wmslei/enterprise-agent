"""Container wiring all control-plane services (mirrors the old agent_core/core.py pattern).

Since docs/13 the panel is a pure business layer: identity/vault/HITL/systems.
User-facing messaging, binding state, sessions, usage quota and reconciliation
all live in gateway-back; the panel reaches users exclusively through
BackClient and receives action clicks on /webhooks/back.
"""

import asyncio
import logging

import httpx

from control_plane import db
from control_plane.approvals import service as approvals
from control_plane.audit import Audit
from control_plane.back_client import BackClient
from control_plane.config import Settings
from control_plane.identity.service import IdentityService
from control_plane.identity.vault import Vault
from control_plane.inbox import Inbox
from control_plane.lifecycle import on_disabled, on_enabled
from control_plane.mcp_server.resolve import Resolver
from control_plane.pending import PendingService
from control_plane.systems.client import OAuthClient, SystemRegistry
from control_plane.tenants import TenantStore, seed_default_tenant

log = logging.getLogger("control_plane")


class Hub:
    """Business-layer container: identity, vault, HITL, system events."""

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
        self.back = BackClient(settings, self.http)
        self.identity = IdentityService(self.conn, settings, self.audit)
        self.pending = PendingService(self.conn, settings, self.audit)
        self.mcp_resolver = Resolver(self)
        self.tenants = TenantStore(self.conn, known_systems=set(settings.systems))
        self.inbox = Inbox(self.conn, self.audit, lambda row, data: self._dispatch(row, data))
        self._bg: list[asyncio.Task] = []

    @classmethod
    async def create(cls, settings: Settings, **kwargs) -> "Hub":
        conn = kwargs.pop("conn", None) or await db.connect(settings.db_path)
        hub = cls(settings, conn, **kwargs)
        # docs/14 decision 5: the 'default' tenant config is pre-seeded from the
        # built-in definitions and validated against the configured systems.
        await seed_default_tenant(hub.tenants)
        return hub

    # --- messaging helpers (all via gateway-back) ------------------------------------

    async def reply(self, uid: str, text: str, context: dict | None = None) -> None:
        """Queue a user-facing text message on gateway-back's outbox."""
        from common.ids import new_id
        payload = {
            "msg_id": new_id("msg"), "to": uid,
            "message": {"type": "text", "text": text},
            "context": context,
            "delivery": {"mode": "reply" if context else "push", "must_deliver": False},
        }
        status, body = await self.back.send(payload)
        if status not in (200, 202):
            log.warning("back send failed for %s: http %s %s", uid, status, body)

    async def notify_reauth(self, uid: str, system: str, force: bool = False) -> None:
        """Reauth link, rate-limited by gateway-back (notice kind 'reauth').
        force bypasses the interval (user just re-enabled)."""
        ticket = await self.identity.create_ticket("reauth", system, agent_user_id=uid)
        link = f"{self.s.hub_public_url}/oauth/reauth?ticket={ticket}"
        status, body = await self.back.notify(
            uid, "reauth", f"你的内部系统授权已失效，请点击链接重新授权：{link}", force=force)
        if status in (200, 202) and body.get("queued", True):
            await self.audit.write(uid, "hub", "identity.reauth_requested", None, {"system": system})
        else:
            log.warning("back reauth notice failed for %s: http %s %s", uid, status, body)

    async def notify_bind(self, uid: str, system: str) -> None:
        """On-demand additional-system bind (docs/10 §7): rate-limited by
        gateway-back (notice kind bind_required_<system>)."""
        kind = f"bind_required_{system}"
        ticket = await self.identity.create_ticket("bind", system, agent_user_id=uid)
        link = f"{self.s.hub_public_url}/oauth/bind?ticket={ticket}"
        display = self.s.systems[system].display_name
        status, body = await self.back.notify(
            uid, kind, f"使用{display}还需要一次授权，请点击链接完成：{link}")
        if status in (200, 202) and body.get("queued", True):
            await self.audit.write(uid, "hub", "identity.bind_requested", None, {"system": system})
        else:
            log.warning("back bind notice failed for %s: http %s %s", uid, status, body)

    # --- event dispatch (inbox consumer) ----------------------------------------------

    async def _dispatch(self, row, data: dict) -> None:
        uid = row["agent_user_id"]
        t = row["type"]
        source = row["source"]
        if source == "back":
            if t == "action.invoked":
                await approvals.on_action(self, uid, data)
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
            self._bg = [asyncio.create_task(self._maintenance_loop())]

    async def stop(self) -> None:
        for t in self._bg:
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        await self.inbox.shutdown()
        if self._owns_http:
            await self.http.aclose()
        await self.conn.close()