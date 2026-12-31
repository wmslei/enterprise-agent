"""gateway_back assembly: bindings, sessions, outbox, inbox, reconcile (docs/13)."""

import asyncio
import logging

import httpx

from gateway_back import db
from gateway_back.agent_client import AgentClient
from gateway_back.binding_flow import BindingFlow
from gateway_back.config import Settings
from gateway_back.front_client import FrontClient
from gateway_back.inbox import Inbox
from gateway_back.outbox import Outbox
from gateway_back.panel_client import PanelClient
from gateway_back.reconcile import Reconciler
from gateway_back.sessions import Sessions
from gateway_back.usage import UsageService

log = logging.getLogger("gateway_back")


class Hub:
    def __init__(self, settings: Settings, conn, http: httpx.AsyncClient | None = None):
        self.s = settings
        self.conn = conn
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient(timeout=15.0)

        self.front = FrontClient(settings, self.http)
        self.panel = PanelClient(settings, self.http)
        self.agent = AgentClient(settings, self.http)
        self.binding_flow = BindingFlow(settings, conn, self)
        self.sessions = Sessions(conn, self)
        self.usage = UsageService(conn, settings)
        self.outbox = Outbox(conn, self.front, self.panel)
        self.inbox = Inbox(conn, self._dispatch)
        self.reconciler = Reconciler(self)
        self._bg: list[asyncio.Task] = []

    async def reply(self, agent_user_id: str, text: str, context: dict | None = None) -> str:
        """Send a plain text reply (reply mode when a context is given)."""
        from common.models import TextMessage
        return await self.outbox.send(
            agent_user_id, TextMessage(type="text", text=text).model_dump(mode="json"),
            context, mode="reply" if context else "push")

    async def _dispatch(self, row, data: dict) -> None:
        from gateway_back import consumers, inbound
        if row["source"] == "front":
            if row["type"] == "inbound.message":
                await inbound.on_inbound(self, row, data)
            elif row["type"] == "action.invoked":
                await self._forward_action(row, data)
        elif row["source"] == "agent":
            await consumers.on_agent_event(self, row, data)

    async def _forward_action(self, row, data: dict) -> None:
        """Build the ActionInvoked envelope and queue it for the panel webhook (§5.6)."""
        from common.models import ActionContext, ActionInvoked
        action = ActionInvoked(
            agent_user_id=row["agent_user_id"],
            action_token=data["action_token"],
            action_id=data["action_id"],
            context=ActionContext(
                conversation_id=data["conversation_id"],
                message_ref=data.get("message_ref") or "",
                scope=data.get("scope") or "direct",
                channel_metadata=data.get("metadata") or {}),
        )
        await self.outbox.send_action(row["agent_user_id"], action)

    def start(self) -> None:
        if not self.s.background:
            return
        self._bg.append(asyncio.create_task(self.inbox.recover()))
        self._bg.append(asyncio.create_task(self.outbox.run_forever()))
        self._bg.append(asyncio.create_task(self.reconciler.start()))

    async def stop(self) -> None:
        for t in self._bg:
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        self._bg.clear()
        await self.reconciler.stop()
        await self.outbox.stop()
        await self.inbox.shutdown()
        if self._owns_http:
            await self.http.aclose()
        await self.conn.close()