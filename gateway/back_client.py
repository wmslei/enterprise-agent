"""Delivery of gateway-front -> gateway-back events: hub_outbox with signing,
backoff retry, and strict per-route_key FIFO (docs/13 §5.1).

route_key = f"{channel}:{channel_user_id}" keeps one user's events ordered even
across channels. Unrecoverable events are dead-lettered with one throttled
plain-text apology through the channel adapters (docs/05 §4.2).
"""

import asyncio
import json
import logging

import httpx

from common import clock, signing
from common.ids import new_id

from gateway import db

log = logging.getLogger("gateway")

BACKOFF = [1, 5, 30, 120, 600]
MAX_ATTEMPTS = 8
DEAD_NOTICE_WINDOW = 600.0  # at most one dead-letter notice per user per 10 minutes
DEAD_NOTICE_TEXT = "服务暂时不可用，请稍后再试。"


def route_key_of(channel: str, channel_user_id: str) -> str:
    return f"{channel}:{channel_user_id}"


class BackOutbox:
    def __init__(self, settings, conn, http: httpx.AsyncClient | None = None):
        self.s = settings
        self.conn = conn
        self.http = http  # injectable for tests; created lazily otherwise
        self.hub = None   # set by GatewayHub; enables the dead-letter fallback
        self._kick = asyncio.Event()
        self._dead_notices: dict[str, float] = {}  # route_key -> last notice ts

    async def _client(self) -> httpx.AsyncClient:
        if self.http is None:
            self.http = httpx.AsyncClient(timeout=5.0)
        return self.http

    async def close(self) -> None:
        if self.http is not None:
            await self.http.aclose()
            self.http = None

    # --- enqueue -----------------------------------------------------------------

    async def enqueue(self, route_key: str, event_type: str, data) -> str:
        """Queue one front -> back event. `data` is a dict or a pydantic model."""
        assert isinstance(route_key, str) and route_key
        if not isinstance(data, dict):
            data = data.model_dump(mode="json")
        event_id = new_id("evt")
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO hub_outbox(event_id,route_key,type,data_json,next_attempt_at,created_at) "
                "VALUES(?,?,?,?,?,?)",
                event_id, route_key, event_type, json.dumps(data, ensure_ascii=False),
                clock.now(), clock.now())
        self._kick.set()
        return event_id

    # --- delivery ------------------------------------------------------------------

    async def process_due(self) -> int:
        """One pass over all route keys. Returns the number of rows that reached a final state."""
        rows = await db.fetchall(self.conn, "SELECT DISTINCT route_key FROM hub_outbox WHERE status='pending'")
        done = 0
        for r in rows:
            done += await self._drain_route(r["route_key"])
        return done

    async def _drain_route(self, route_key: str) -> int:
        done = 0
        while True:
            row = await db.fetchone(
                self.conn,
                "SELECT * FROM hub_outbox WHERE route_key=? AND status='pending' ORDER BY seq LIMIT 1",
                (route_key,))
            if not row or row["next_attempt_at"] > clock.now():
                return done  # head-of-line blocking keeps per-route order
            outcome = await self._attempt(row)
            if outcome != "retry":
                if outcome in ("sent", "dead"):
                    done += 1
                return done

    async def _attempt(self, row) -> str:
        envelope = {
            "event_id": row["event_id"],
            "type": row["type"],
            "ts": clock.now_iso(),
            "data": json.loads(row["data_json"]),
        }
        raw = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json",
                   **signing.make_headers(self.s.k_front_to_back, raw)}
        try:
            r = await (await self._client()).post(self.s.back_webhook, content=raw, headers=headers)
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
        await self._notify_dead(row["route_key"])
        return "dead"

    async def _notify_dead(self, route_key: str) -> None:
        """Dead-letter fallback: never drop a message silently. The event data
        carries channel/channel_user_id (docs/13 §5.1), throttled per route."""
        if self.hub is None:
            return
        now = clock.now()
        last = self._dead_notices.get(route_key)
        if last is not None and now - last < DEAD_NOTICE_WINDOW:
            return
        self._dead_notices[route_key] = now
        try:
            channel, channel_user_id = route_key.split(":", 1)
        except ValueError:
            return
        adapter = self.hub.adapters.get(channel)
        if adapter is None:
            return
        from common.models import TextMessage
        from gateway.adapters.base import ChannelTarget
        try:
            await adapter.send(ChannelTarget(channel_user_id=channel_user_id),
                               TextMessage(type="text", text=DEAD_NOTICE_TEXT))
        except Exception:
            log.warning("dead-letter notice failed on %s", channel, exc_info=True)

    # --- front -> back REST (bound checks for simple_chat) --------------------------

    async def binding_status(self, channel: str, channel_user_id: str) -> bool:
        """GET /bindings/status on gateway-back, signed with K_FRONT_TO_BACK."""
        raw = b""
        headers = {"Content-Type": "application/json",
                   **signing.make_headers(self.s.k_front_to_back, raw)}
        try:
            r = await (await self._client()).request(
                "GET", f"{self.s.back_api_url}/bindings/status",
                params={"channel": channel, "channel_user_id": channel_user_id},
                content=raw, headers=headers)
            if r.status_code == 200:
                return bool(r.json().get("bound"))
        except (httpx.HTTPError, ValueError):
            pass
        return False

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