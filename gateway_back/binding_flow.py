"""Binding state machine (docs/13 §6). back owns the state: it mints states,
answers the panel's confirm/ensure calls, and notifies the user through front.

The binding link points at the panel's /oauth/bind?state=... page; the panel
never touches binding_states.
"""

import hashlib
import logging
from secrets import token_urlsafe

from gateway_back import bindings, db
from gateway_back.config import Settings
from common import clock
from common.errors import ApiError
from common.ids import new_id
from common.models import BindingDisplay, TextMessage, SendTarget

log = logging.getLogger("gateway_back")

NOTICE_WINDOW = 600


class BindingFlow:
    def __init__(self, settings: Settings, conn, hub):
        self.s = settings
        self.conn = conn
        self.hub = hub
        self._plaintext: dict = {}  # (channel, channel_user_id) -> last state sent

    @staticmethod
    def _hash(state: str) -> str:
        return hashlib.sha256(state.encode()).hexdigest()

    async def _state_for(self, channel: str, channel_user_id: str, tenant_id: str = "default") -> str:
        """Return a valid state for the identity, minting one when none is usable."""
        now = clock.now()
        row = await db.fetchone(
            self.conn,
            "SELECT state_hash, expires_at FROM binding_states WHERE channel=? AND channel_user_id=? "
            "AND used_at IS NULL ORDER BY created_at DESC LIMIT 1",
            (channel, channel_user_id))
        if row and row["expires_at"] > now:
            plain = self._plaintext.get((channel, channel_user_id))
            if plain:
                return plain
        state = "bst_" + token_urlsafe(24)
        self._plaintext[(channel, channel_user_id)] = state
        await db.run(
            self.conn,
            "INSERT INTO binding_states(state_hash,channel,channel_user_id,created_at,expires_at,tenant_id) "
            "VALUES(?,?,?,?,?,?)",
            (self._hash(state), channel, channel_user_id, now, now + self.s.bind_state_ttl, tenant_id))
        return state

    async def guide(self, channel: str, channel_user_id: str, conversation_id: str,
                    tenant_id: str = "default") -> None:
        """Send the binding guide for an identity, at most one link per throttle window."""
        now = clock.now()
        row = await db.fetchone(
            self.conn, "SELECT * FROM bind_throttle WHERE channel=? AND channel_user_id=?",
            (channel, channel_user_id))
        if row is None or now - row["window_start"] > self.s.bind_throttle_window:
            # new window: mint (or reuse) a state and send the link
            state = await self._state_for(channel, channel_user_id, tenant_id)
            link = f"{self.s.panel_public_url}/oauth/bind?state={state}"
            text = f"你还没有绑定账号，请点击链接完成绑定：{link}"
            async with db.tx(self.conn):
                await db.run(
                    self.conn,
                    "INSERT OR REPLACE INTO bind_throttle(channel,channel_user_id,window_start,link_count,notice_sent) "
                    "VALUES(?,?,?,1,0)",
                    (channel, channel_user_id, now))
        elif row["link_count"] >= 1 and not row["notice_sent"]:
            # link already sent this window: one "check your messages" notice at most
            text = "绑定链接已发送，请先完成绑定。"
            async with db.tx(self.conn):
                await db.run(
                    self.conn,
                    "UPDATE bind_throttle SET notice_sent=1 WHERE channel=? AND channel_user_id=?",
                    (channel, channel_user_id))
        else:
            return

        # No binding exists for this identity, so there is no agent_user_id and no
        # outbox row: send directly through front (reply mode targets the same
        # conversation). Losing a guide is acceptable — the next message re-triggers.
        await self.hub.front.send({
            "msg_id": new_id("msg"), "to": "",
            "message": TextMessage(type="text", text=text).model_dump(mode="json"),
            "context": {"conversation_id": conversation_id},
            "delivery": {"mode": "reply"}, "targets": [],
        })

    async def _bind(self, state: str, agent_user_id: str, display: BindingDisplay,
                    system: str | None) -> bool:
        """Core confirm/ensure path: validate the state, create the binding, notify."""
        h = self._hash(state)
        now = clock.now()
        row = await db.fetchone(self.conn, "SELECT * FROM binding_states WHERE state_hash=?", (h,))
        if row is None:
            raise ApiError(404, "not_found")
        # Cross-tenant guard (docs/14 §2/§5): case b's agent_user arrives from the
        # panel's global identity lookup and may belong to another tenant; case a
        # enforces the same rule at creation time (find_or_create_by_emp_no).
        urow = await db.fetchone(self.conn, "SELECT tenant_id FROM agent_users WHERE agent_user_id=?",
                                 (agent_user_id,))
        if urow and (urow["tenant_id"] or "default") != (row["tenant_id"] or "default"):
            raise ApiError(409, "tenant_mismatch", "该内部账号属于其他企业，无法绑定到当前渠道。")
        bound = await bindings.get_active(self.conn, row["channel"], row["channel_user_id"])
        if bound and bound["agent_user_id"] != agent_user_id:
            raise ApiError(409, "conflict", "identity already bound to another agent_user")
        other = await db.fetchone(
            self.conn,
            "SELECT channel, channel_user_id FROM channel_bindings WHERE agent_user_id=? AND status='active' "
            "AND NOT (channel=? AND channel_user_id=?)",
            (agent_user_id, row["channel"], row["channel_user_id"]))
        if other:
            raise ApiError(409, "conflict", "agent_user already bound on this channel")
        if row["used_at"] is not None:
            if row["expires_at"] <= now:
                raise ApiError(410, "expired")
            return True  # idempotent replay of a successful confirm
        if row["expires_at"] <= now:
            raise ApiError(410, "expired")
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE binding_states SET used_at=? WHERE state_hash=?", (now, h))
            await bindings.create(self.conn, row["channel"], row["channel_user_id"], agent_user_id,
                                  display.name, system, row["tenant_id"])
        log.info("binding created: %s/%s -> %s", row["channel"], row["channel_user_id"], agent_user_id)
        await self._notify_bound(row["channel"], row["channel_user_id"], agent_user_id, display.name)
        await self._notify_other_channels(agent_user_id, row["channel"])
        return True

    async def confirm(self, state: str, agent_user_id: str, display: BindingDisplay,
                      system: str | None = None) -> bool:
        """Case b (docs/13 §6): the panel already knows the agent_user for this emp_no."""
        return await self._bind(state, agent_user_id, display, system)

    async def ensure(self, state: str, emp_no: str, display: BindingDisplay,
                     system: str | None = None) -> tuple[str, str]:
        """Case a (docs/13 §6): resolve the agent_user by emp_no, then bind.

        Returns (agent_user_id, display_name).
        """
        # The tenant was fixed when the state was minted (docs/14 T1); the
        # cross-tenant guard inside find_or_create_by_emp_no keys off it.
        state_row = await db.fetchone(
            self.conn, "SELECT tenant_id FROM binding_states WHERE state_hash=?", (self._hash(state),))
        tenant_id = state_row["tenant_id"] if state_row else "default"
        agent_user_id = await bindings.find_or_create_by_emp_no(self.conn, emp_no, display.name,
                                                                tenant_id)
        if await bindings.user_status(self.conn, agent_user_id) == "disabled":
            raise ApiError(409, "conflict", "该账号已停用，无法绑定。")
        await self._bind(state, agent_user_id, display, system)
        row = await db.fetchone(self.conn, "SELECT display_name FROM agent_users WHERE agent_user_id=?",
                                (agent_user_id,))
        return agent_user_id, (row["display_name"] if row and row["display_name"] else display.name)

    async def _notify_bound(self, channel: str, channel_user_id: str, agent_user_id: str, name: str) -> None:
        await self.hub.front.send({
            "msg_id": new_id("msg"), "to": agent_user_id,
            "message": TextMessage(type="text", text=f"已绑定到 {name}，可以开始使用了。").model_dump(mode="json"),
            "delivery": {"mode": "push", "must_deliver": True},
            "targets": [SendTarget(channel=channel, channel_user_id=channel_user_id).model_dump(mode="json")],
        })

    async def _notify_other_channels(self, agent_user_id: str, exclude: str) -> None:
        others = [r for r in await bindings.list_active(self.conn, agent_user_id) if r["channel"] != exclude]
        if not others:
            return
        text = "新增了渠道绑定，当前渠道将不再接收消息。如需解绑，请发送 /unbind。"
        await self.hub.front.send({
            "msg_id": new_id("msg"), "to": agent_user_id,
            "message": TextMessage(type="text", text=text).model_dump(mode="json"),
            "delivery": {"mode": "push", "must_deliver": True},
            "targets": [SendTarget(channel=r["channel"], channel_user_id=r["channel_user_id"]).model_dump(mode="json")
                        for r in others],
        })

    async def unbind(self, agent_user_id: str, channel: str | None = None) -> list:
        """Unbind one channel (or all); returns the removed bindings for the caller."""
        rows = await bindings.list_active(self.conn, agent_user_id)
        removed = []
        for r in rows:
            if channel and r["channel"] != channel:
                continue
            if await bindings.unbind_one(self.conn, r["channel"], r["channel_user_id"]):
                removed.append(dict(r))
        return removed