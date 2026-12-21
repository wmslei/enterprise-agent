"""Delivery of connection->control-plane events: hub_outbox with signing, backoff retry,
and strict per-agent_user FIFO (docs/02 §5.3, contracts §2.2/§2.4/§3)."""

import asyncio
import json
import logging
from datetime import datetime, timezone

import httpx

from common import clock, signing
from common.ids import new_id

from connection import bindings, db

log = logging.getLogger("connection")

BACKOFF = [1, 5, 30, 120, 600]
MAX_ATTEMPTS = 8
DEAD_NOTICE_WINDOW = 600.0  # at most one dead-letter notice per user per 10 minutes
DEAD_NOTICE_TEXT = "服务暂时不可用，请稍后再试。"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HubOutbox:
    def __init__(self, settings, conn, http: httpx.AsyncClient | None = None):
        self.s = settings
        self.conn = conn
        self.http = http  # injectable for tests; created lazily otherwise
        self.hub = None   # set by ConnectionHub; enables the dead-letter fallback
        self._kick = asyncio.Event()
        self._dead_notices: dict[str, float] = {}  # agent_user_id -> last notice ts

    async def _client(self) -> httpx.AsyncClient:
        if self.http is None:
            self.http = httpx.AsyncClient(timeout=5.0)
        return self.http

    async def close(self) -> None:
        if self.http is not None:
            await self.http.aclose()
            self.http = None

    # --- enqueue -----------------------------------------------------------------

    async def enqueue(self, agent_user_id: str, event_type: str, data: dict) -> str:
        assert isinstance(agent_user_id, str) and agent_user_id
        event_id = new_id("evt")
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO hub_outbox(event_id,agent_user_id,type,data_json,next_attempt_at,created_at) "
                "VALUES(?,?,?,?,?,?)",
                event_id, agent_user_id, event_type, json.dumps(data, ensure_ascii=False),
                clock.now(), clock.now())
        self._kick.set()
        return event_id

    # --- delivery ------------------------------------------------------------------

    async def process_due(self) -> int:
        """One pass over all users. Returns the number of rows that reached a final state."""
        rows = await db.fetchall(self.conn, "SELECT DISTINCT agent_user_id FROM hub_outbox WHERE status='pending'")
        done = 0
        for r in rows:
            done += await self._drain_user(r["agent_user_id"])
        return done

    async def _drain_user(self, uid: str) -> int:
        done = 0
        while True:
            row = await db.fetchone(
                self.conn,
                "SELECT * FROM hub_outbox WHERE agent_user_id=? AND status='pending' ORDER BY seq LIMIT 1",
                (uid,))
            if not row or row["next_attempt_at"] > clock.now():
                return done  # head-of-line blocking keeps per-user order
            outcome = await self._attempt(row)
            if outcome != "retry":
                if outcome in ("sent", "dead"):
                    done += 1
                return done

    async def _attempt(self, row) -> str:
        envelope = {
            "event_id": row["event_id"],
            "type": row["type"],
            "ts": _iso(clock.now()),
            "data": json.loads(row["data_json"]),
        }
        raw = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json",
                   **signing.make_headers(self.s.k_conn_to_hub, raw)}
        url = f"{self.s.hub_api_url}/webhooks/connection"
        try:
            r = await (await self._client()).post(url, content=raw, headers=headers)
        except httpx.HTTPError as e:
            return await self._retry(row, type(e).__name__)
        if 200 <= r.status_code < 300:
            async with db.tx(self.conn):
                await db.run(self.conn, "UPDATE hub_outbox SET status='sent', attempts=attempts+1 WHERE seq=?",
                             (row["seq"],))
            return "sent"
        if r.status_code == 429 or r.status_code >= 500:
            return await self._retry(row, f"http_{r.status_code}")
        return await self._dead(row, f"http_{r.status_code}", row["attempts"] + 1)

    async def _retry(self, row, error: str) -> str:
        attempts = row["attempts"] + 1
        if attempts >= MAX_ATTEMPTS:
            return await self._dead(row, error, attempts)
        delay = BACKOFF[min(attempts - 1, len(BACKOFF) - 1)]
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE hub_outbox SET attempts=?, next_attempt_at=?, last_error=? WHERE seq=?",
                         attempts, clock.now() + delay, error, row["seq"])
        return "retry"

    async def _dead(self, row, error: str, attempts: int) -> str:
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE hub_outbox SET status='dead', attempts=?, last_error=? WHERE seq=?",
                         attempts, error, row["seq"])
        log.error("hub_outbox event %s dead: %s", row["event_id"], error)
        await self._notify_dead(row["agent_user_id"])
        return "dead"

    async def _notify_dead(self, agent_user_id: str) -> None:
        """Dead-letter fallback (docs/05 §4.2): never drop a message silently.

        Sends one plain-text apology through whatever adapters the user has active,
        rate-limited to one notice per user per window.
        """
        if self.hub is None:
            return
        now = clock.now()
        last = self._dead_notices.get(agent_user_id)
        if last is not None and now - last < DEAD_NOTICE_WINDOW:
            return
        self._dead_notices[agent_user_id] = now
        from common.models import TextMessage
        from connection.adapters.base import ChannelTarget
        rows = await bindings.list_active(self.conn, agent_user_id)
        for r in rows:
            adapter = self.hub.adapters.get(r["channel"])
            if adapter is None:
                continue
            try:
                await adapter.send(
                    ChannelTarget(channel_user_id=r["channel_user_id"]),
                    TextMessage(type="text", text=DEAD_NOTICE_TEXT))
            except Exception:
                log.warning("dead-letter notice failed for %s on %s", agent_user_id, r["channel"], exc_info=True)

    async def run_forever(self, interval: float = 0.5) -> None:
        while True:
            try:
                await self.process_due()
            except Exception:
                log.exception("hub_outbox pass failed")
            try:
                await asyncio.wait_for(self._kick.wait(), interval)
            except asyncio.TimeoutError:
                pass
            self._kick.clear()