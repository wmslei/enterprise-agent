"""Inbound queue: dedupe + one serial consumer per agent_user (docs/13 §5).

front events (inbound.message / action.invoked) and agent events land here
first; a per-user consumer processes them in arrival order so replies and
actions interleave correctly. Rows with `status='ignored'` are dedupe markers
only (e.g. guide replies sent inline, actions for unbound identities).
"""

import asyncio
import json
import logging
import traceback

from gateway_back import db
from common import clock

log = logging.getLogger("gateway_back")

MAX_ERROR = 500


class Inbox:
    def __init__(self, conn, dispatch):
        self.conn = conn
        self._dispatch = dispatch  # async (row, data) -> None
        # Per-user consumption locks: one user's events stay strictly ordered,
        # while a slow dispatch (e.g. agent retries) never blocks other users.
        # DB access itself is serialized by the connection-level tx lock.
        self._locks: dict = {}
        self._kicks: dict = {}
        self._workers: dict = {}
        self._stopping = False

    def _kick(self, agent_user_id):
        # Ensure a worker exists first, then signal it: a kick that races with a
        # worker's exit must not lose the wake-up (the worker re-checks _kicks
        # before quitting).
        self._ensure_worker(agent_user_id)
        ev = self._kicks.setdefault(agent_user_id, asyncio.Event())
        ev.set()

    async def seen(self, source: str, event_id: str) -> bool:
        row = await db.fetchone(
            self.conn, "SELECT 1 x FROM inbox WHERE source=? AND event_id=?", (source, event_id))
        return row is not None

    async def enqueue(self, source: str, event_id: str, type: str, agent_user_id, payload: dict,
                      status: str = "pending", run_id: str | None = None,
                      session_id: str | None = None) -> None:
        """status: 'pending' joins the consumer queue; 'ignored' is a dedupe marker only."""
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO inbox(source,event_id,type,agent_user_id,run_id,session_id,payload_json,status,received_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                source, event_id, type, agent_user_id, run_id, session_id,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")), status, clock.now())
        if status == "pending":
            self._kick(agent_user_id)

    async def ignore_pending(self, agent_user_id: str, types_prefix: tuple) -> int:
        """Mark a user's queued events ignored (compliance: disable must stop processing)."""
        marks = ",".join("?" for _ in types_prefix)
        n = await db.run(
            self.conn,
            f"UPDATE inbox SET status='ignored', processed_at=? WHERE agent_user_id=? "
            f"AND status='pending' AND (type LIKE ? OR type LIKE ?)",
            (clock.now(), agent_user_id, *types_prefix))
        if n:
            log.info("inbox: ignored %d pending event(s) for %s", n, agent_user_id)
        return n

    # --- workers -------------------------------------------------------------------

    async def _consume(self, agent_user_id):
        while True:
            row = await db.fetchone(
                self.conn,
                "SELECT * FROM inbox WHERE agent_user_id=? AND status='pending' ORDER BY id LIMIT 1",
                (agent_user_id,))
            if row is None:
                return
            await db.run(self.conn, "UPDATE inbox SET status='processing' WHERE id=?", (row["id"],))
            try:
                await self._dispatch(row, json.loads(row["payload_json"]))
                await db.run(self.conn, "UPDATE inbox SET status='done', processed_at=? WHERE id=?",
                             (clock.now(), row["id"]))
            except Exception:
                err = traceback.format_exc(limit=5)
                log.error("inbox consume failed: %s", err)
                await db.run(self.conn, "UPDATE inbox SET status='failed', processed_at=?, error=? WHERE id=?",
                             (clock.now(), err[:MAX_ERROR], row["id"]))

    async def _worker(self, agent_user_id):
        lock = self._locks.setdefault(agent_user_id, asyncio.Lock())
        while not self._stopping:
            async with lock:
                await self._consume(agent_user_id)
            ev = self._kicks.pop(agent_user_id, None)
            if ev is not None:
                ev.clear()
            if self._stopping:
                break
            # A kick that raced in while draining keeps the worker alive.
            if agent_user_id in self._kicks and self._kicks[agent_user_id].is_set():
                continue
            self._workers.pop(agent_user_id, None)
            return  # worker exits when the user has no pending work

    def _ensure_worker(self, agent_user_id):
        if self._stopping:
            return
        if not self._workers.get(agent_user_id):
            self._workers[agent_user_id] = asyncio.create_task(self._worker(agent_user_id))

    async def drain(self) -> None:
        """Process all pending events now (used by tests)."""
        rows = await db.fetchall(
            self.conn, "SELECT DISTINCT agent_user_id FROM inbox WHERE status='pending'")
        tasks = []
        for r in rows:
            self._ensure_worker(r["agent_user_id"])
            tasks.extend(t for t in self._workers.values())
        for t in tasks:
            await t

    async def shutdown(self) -> None:
        self._stopping = True
        for ev in self._kicks.values():
            ev.set()
        if self._workers:
            await asyncio.gather(*self._workers.values(), return_exceptions=True)
        self._workers.clear()

    async def recover(self) -> None:
        """Requeue events left 'processing' by a crash (docs/05 §5.5: at-least-once)."""
        n = await db.run(
            self.conn, "UPDATE inbox SET status='pending', error='recovered after restart' "
                       "WHERE status='processing'")
        if n:
            log.warning("inbox: requeued %d event(s) stuck in processing", n)
        rows = await db.fetchall(self.conn, "SELECT DISTINCT agent_user_id FROM inbox WHERE status='pending'")
        for r in rows:
            self._kick(r["agent_user_id"])
        for agent_user_id in list(self._kicks):
            self._ensure_worker(agent_user_id)