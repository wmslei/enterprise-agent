"""Unbound flow: binding state generation, throttling, link reuse; plus the
binding confirm / unbind operations called by the control plane (docs/02 §6, contracts §5.3-5.4)."""

import hashlib
import logging
import secrets

from common import clock
from common.errors import ApiError
from common.models import TextMessage

from gateway import bindings, db
from gateway.adapters.base import ChannelTarget

log = logging.getLogger("gateway")


def _hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


class BindingFlow:
    def __init__(self, settings, conn, hub):
        self.s = settings
        self.conn = conn
        self.hub = hub
        # Plaintext states live only in memory (so the same link can be resent);
        # the database stores SHA-256 hashes only.
        self._plaintext: dict[str, tuple[str, float]] = {}

    # --- unbound inbound ------------------------------------------------------

    async def guide(self, channel: str, channel_user_id: str, conversation_ref: str):
        """Reply to an unbound identity with a binding link (or a throttled notice)."""
        now = clock.now()
        window = self.s.bind_throttle_window
        thr = await db.fetchone(
            self.conn, "SELECT * FROM bind_throttle WHERE channel=? AND channel_user_id=?",
            (channel, channel_user_id))
        if not thr or now - thr["window_start"] > window:
            await db.run(
                self.conn,
                "INSERT INTO bind_throttle(channel,channel_user_id,window_start,link_count,notice_sent) "
                "VALUES(?,?,?,0,0) ON CONFLICT(channel,channel_user_id) DO UPDATE SET "
                "window_start=excluded.window_start, link_count=0, notice_sent=0",
                channel, channel_user_id, now)
            thr = await db.fetchone(
                self.conn, "SELECT * FROM bind_throttle WHERE channel=? AND channel_user_id=?",
                (channel, channel_user_id))

        if thr["link_count"] >= 1:  # window exhausted: at most one notice per window
            if not thr["notice_sent"]:
                await db.run(
                    self.conn, "UPDATE bind_throttle SET notice_sent=1 WHERE channel=? AND channel_user_id=?",
                    (channel, channel_user_id))
                await self._reply(channel, channel_user_id, conversation_ref, "绑定链接已发送，请先完成绑定。")
            return

        state = await self._state_for(channel, channel_user_id)
        link = f"{self.s.hub_public_url}/oauth/bind?state={state}"
        await db.run(
            self.conn, "UPDATE bind_throttle SET link_count=1 WHERE channel=? AND channel_user_id=?",
            (channel, channel_user_id))
        await self._reply(channel, channel_user_id, conversation_ref,
                          f"你还没有绑定账号，请点击链接完成绑定：{link}")

    async def _state_for(self, channel: str, channel_user_id: str) -> str:
        """Reuse a live unused state when its plaintext is still cached; otherwise mint one."""
        now = clock.now()
        row = await db.fetchone(
            self.conn,
            "SELECT state_hash FROM binding_states WHERE channel=? AND channel_user_id=? AND used_at IS NULL "
            "AND expires_at>? ORDER BY created_at DESC LIMIT 1",
            (channel, channel_user_id, now))
        if row and row["state_hash"] in self._plaintext:
            return self._plaintext[row["state_hash"]][0]
        state = secrets.token_urlsafe(32)
        h = _hash(state)
        await db.run(
            self.conn,
            "INSERT INTO binding_states(state_hash,channel,channel_user_id,created_at,expires_at) VALUES(?,?,?,?,?)",
            h, channel, channel_user_id, now, now + self.s.bind_state_ttl)
        self._plaintext[h] = (state, now + self.s.bind_state_ttl)
        return state

    async def _reply(self, channel: str, channel_user_id: str, conversation_ref: str, text: str):
        adapter = self.hub.adapters.get(channel)
        if adapter is None:
            log.warning("no adapter for channel %s; cannot send binding guidance", channel)
            return
        result = await adapter.send(
            ChannelTarget(channel_user_id=channel_user_id, conversation_ref=conversation_ref),
            TextMessage(type="text", text=text))
        if not result.ok:
            log.warning("binding guidance delivery failed on %s: %s", channel, result.error)

    # --- confirm (contracts §5.3) -----------------------------------------------

    async def confirm(self, state: str, agent_user_id: str, display_name: str,
                      system: str | None = None) -> bool:
        h = _hash(state)
        row = await db.fetchone(self.conn, "SELECT * FROM binding_states WHERE state_hash=?", (h,))
        if row is None:
            raise ApiError(404, "not_found", "binding state not found")
        now = clock.now()
        identity_bound = await bindings.get_active(self.conn, row["channel"], row["channel_user_id"])
        if identity_bound and identity_bound["agent_user_id"] != agent_user_id:
            raise ApiError(409, "conflict", "this channel identity is already bound to another account")
        # one agent_user holds one active binding per channel (docs/10 §5.1)
        agent_bound = await db.fetchone(
            self.conn,
            "SELECT channel_user_id FROM channel_bindings WHERE channel=? AND agent_user_id=? AND status='active'",
            (row["channel"], agent_user_id))
        if agent_bound and agent_bound["channel_user_id"] != row["channel_user_id"]:
            raise ApiError(409, "conflict", "this account is already bound on this channel; unbind first")
        if row["used_at"] is not None or row["expires_at"] <= now:
            if identity_bound and identity_bound["agent_user_id"] == agent_user_id:
                return True  # idempotent replay of the same confirmation
            raise ApiError(410, "expired", "binding state expired or already used")

        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE binding_states SET used_at=? WHERE state_hash=?", now, h)
            await bindings.create(self.conn, row["channel"], row["channel_user_id"], agent_user_id,
                                  display_name, system=system)

        # Notifications (docs/02 §6.2 steps 5-6): failures never roll back the binding.
        try:
            await self._notify_bound(row, display_name)
            await self._notify_other_channels(row, agent_user_id)
        except Exception:
            log.exception("binding notifications failed")
        return True

    async def _notify_bound(self, state_row, display_name: str):
        adapter = self.hub.adapters.get(state_row["channel"])
        if adapter is None:
            return
        await adapter.send(
            ChannelTarget(channel_user_id=state_row["channel_user_id"]),
            TextMessage(type="text", text=f"已绑定到 {display_name}，可以开始使用了。"))

    async def _notify_other_channels(self, state_row, agent_user_id: str):
        for b in await bindings.list_active(self.conn, agent_user_id):
            if b["channel"] == state_row["channel"] and b["channel_user_id"] == state_row["channel_user_id"]:
                continue
            adapter = self.hub.adapters.get(b["channel"])
            if adapter is None:
                continue
            await adapter.send(
                ChannelTarget(channel_user_id=b["channel_user_id"]),
                TextMessage(type="text", text=(
                    f"新增了渠道绑定：{state_row['channel']} 账号 {state_row['channel_user_id']}。"
                    "若不是本人操作，请发送 /unbind 解绑或联系管理员。")))

    # --- unbind (contracts §5.4) ---------------------------------------------------

    async def unbind(self, agent_user_id: str, channel: str | None, reason: str) -> int:
        """Unbind; returns the number of bindings remaining afterwards."""
        if reason == "offboarding" or channel is None:
            await bindings.unbind_all(self.conn, agent_user_id)
            return 0
        row = await db.fetchone(
            self.conn,
            "SELECT channel_user_id FROM channel_bindings WHERE agent_user_id=? AND channel=? AND status='active'",
            (agent_user_id, channel))
        if not row:
            raise ApiError(404, "not_found", "no active binding for this channel")
        await bindings.unbind_one(self.conn, channel, row["channel_user_id"])
        return await bindings.count_active(self.conn, agent_user_id)