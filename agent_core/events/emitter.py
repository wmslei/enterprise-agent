"""Webhook delivery of run events to the control plane (docs/07 §4.2).

Per-run ordering: an event is only sent when no earlier pending event exists for the
same run. Retries use backoff; exhausted rows go dead and are logged — the control
plane recovers via GET /runs/{id}/events?after_seq=N replay.
"""

import asyncio
import json
import logging

import httpx

from agent_core import db
from agent_core.config import Settings
from common import clock, signing

log = logging.getLogger("agent_core")

BACKOFF = [1, 5, 30, 120, 600]
MAX_ATTEMPTS = 8


class Emitter:
    def __init__(self, settings: Settings, conn, http: httpx.AsyncClient):
        self.s = settings
        self.conn = conn
        self.http = http
        self._kick = asyncio.Event()

    async def process_due(self) -> int:
        rows = await db.fetchall(
            self.conn,
            "SELECT * FROM event_outbox WHERE status='pending' AND next_attempt_at<=? ORDER BY run_id, seq, id",
            clock.now())
        done = 0
        for row in rows:
            # head-of-line per run: wait for earlier events of the same run to leave pending
            earlier = await db.fetchone(
                self.conn,
                "SELECT 1 FROM event_outbox WHERE run_id=? AND seq<? AND status='pending' LIMIT 1",
                (row["run_id"], row["seq"]))
            if earlier:
                continue
            outcome = await self._attempt(row)
            if outcome in ("sent", "dead"):
                done += 1
        return done

    async def _attempt(self, row) -> str:
        envelope = {"event_id": row["event_id"], "run_id": row["run_id"], "session_id": None,
                    "seq": row["seq"], "type": row["type"],
                    "payload": json.loads(row["payload_json"]), "ts": clock.now()}
        # session_id is filled from the run row so the control plane can resolve the user
        run = await db.fetchone(self.conn, "SELECT session_id FROM runs WHERE run_id=?", (row["run_id"],))
        envelope["session_id"] = run["session_id"] if run else ""
        body = json.dumps(envelope, ensure_ascii=False, default=str).encode()
        headers = {"Content-Type": "application/json", **signing.make_headers(self.s.k_agent_to_hub, body)}
        try:
            r = await self.http.post(self.s.control_plane_webhook, content=body, headers=headers)
            status = r.status_code
        except httpx.HTTPError as e:
            return await self._retry(row, type(e).__name__)
        if status == 202 or status == 200:
            async with db.tx(self.conn):
                await db.run(self.conn, "UPDATE event_outbox SET status='sent', attempts=attempts+1 WHERE id=?",
                             (row["id"],))
            return "sent"
        if status == 429 or status >= 500:
            return await self._retry(row, f"http_{status}")
        await self._dead(row, f"http_{status}")
        return "dead"

    async def _retry(self, row, error: str) -> str:
        attempts = row["attempts"] + 1
        if attempts >= MAX_ATTEMPTS:
            return await self._dead(row, error, attempts)
        delay = BACKOFF[min(attempts - 1, len(BACKOFF) - 1)]
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE event_outbox SET attempts=?, next_attempt_at=?, last_error=? WHERE id=?",
                         attempts, clock.now() + delay, error, row["id"])
        return "retry"

    async def _dead(self, row, error: str, attempts: int | None = None) -> str:
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE event_outbox SET status='dead', attempts=?, last_error=? WHERE id=?",
                         attempts or row["attempts"] + 1, error, row["id"])
        log.error("event %s (run %s seq %s) dead: %s", row["event_id"], row["run_id"], row["seq"], error)
        return "dead"

    async def run_forever(self, interval: float = 0.5) -> None:
        while True:
            try:
                await self.process_due()
            except Exception:  # keep the worker alive
                log.exception("event emitter pass failed")
            try:
                await asyncio.wait_for(self._kick.wait(), interval)
            except asyncio.TimeoutError:
                pass
            self._kick.clear()

    def kick(self) -> None:
        self._kick.set()
