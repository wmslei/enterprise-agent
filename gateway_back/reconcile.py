"""Webhook-loss patrol (docs/05 §5.5, docs/13 §5.3).

Terminal run events can be lost in delivery. back polls the agent's session
state and replays *terminal* runs' missed events through the inbox, using
GET /runs/{run_id}/events?after_seq=N. Cursor per session; inbox dedupes on
(source, event_id) so webhook/replay overlap never double-delivers.

Limitation (v1, inherited): patrol only inspects each session's *latest* run.
"""

import asyncio
import logging

from gateway_back import db
from gateway_back.errors import Unavailable
from common import clock

log = logging.getLogger("gateway_back")

# run statuses after which the agent produces no further events for that run
TERMINAL_RUN_STATUS = ("succeeded", "failed", "cancelled", "interrupted")


class Reconciler:
    def __init__(self, hub):
        self.hub = hub
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        if self.hub.s.reconcile_interval > 0:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.patrol_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("reconcile patrol failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.hub.s.reconcile_interval)
            except asyncio.TimeoutError:
                pass

    async def patrol_once(self) -> int:
        """One scan pass; returns how many runs had unreconciled events replayed."""
        rows = await db.fetchall(self.hub.conn, "SELECT session_id FROM user_sessions")
        reconciled = 0
        for r in rows:
            sid = r["session_id"]
            try:
                status, sess = await self.hub.agent.get_session(sid)
            except Unavailable:
                continue
            if status != 200:
                continue
            last = sess.get("last_run") or {}
            run_id, run_status = last.get("run_id"), last.get("status")
            if not run_id or run_status not in TERMINAL_RUN_STATUS:
                continue
            if await self.reconcile_run(sid, run_id):
                reconciled += 1
        return reconciled

    async def reconcile_run(self, session_id: str, run_id: str) -> bool:
        """Replay one terminal run's not-yet-seen events into the inbox."""
        hub = self.hub
        cur = await db.fetchone(
            self.hub.conn, "SELECT * FROM reconcile_cursors WHERE session_id=?", (session_id,))
        after_seq = cur["last_seq"] if cur and cur["last_run_id"] == run_id else 0
        try:
            status, data = await hub.agent.get_events(run_id, after_seq)
        except Unavailable:
            return False
        if status != 200:
            log.warning("reconcile: replay %s failed (http %s)", run_id, status)
            return False
        events = data.get("events") or []
        enqueued = 0
        max_seq = after_seq
        for ev in events:
            max_seq = max(max_seq, ev.get("seq", after_seq))
            if await hub.inbox.seen("agent", ev["event_id"]):
                continue
            uid = await hub.sessions.by_session(session_id)
            if uid is None:
                continue
            await hub.inbox.enqueue("agent", ev["event_id"], ev["type"], uid, ev["payload"],
                                    run_id=run_id, session_id=session_id)
            enqueued += 1
        if max_seq > after_seq:
            await self._set_cursor(session_id, run_id, max_seq)
        return enqueued > 0

    async def _set_cursor(self, session_id: str, run_id: str, seq: int) -> None:
        async with db.tx(self.hub.conn):
            await db.run(
                self.hub.conn,
                "INSERT INTO reconcile_cursors(session_id,last_run_id,last_seq,updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                "last_run_id=excluded.last_run_id, last_seq=excluded.last_seq, "
                "updated_at=excluded.updated_at",
                session_id, run_id, seq, clock.now())