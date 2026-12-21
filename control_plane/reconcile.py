"""Webhook-loss recovery via event replay (docs/05 §5.5, docs/08 §4.3).

The agent's emitter retries webhook delivery, but delivery can still be lost
(control plane down past the retry window → events marked dead). Patrol is the
backstop: every ``reconcile_interval`` it scans every known session, asks the
agent for that session's latest run, and replays *terminal* runs through the
normal inbox path. Two properties make this safe and sufficient for v1:

* inbox dedupes on ``(source, event_id)``, so a webhook/replay overlap can
  never double-deliver; ``reconcile_cursors`` records how far replay advanced
  per session so a partial replay resumes instead of restarting.
* the scan covers *total* webhook loss (including a control-plane restart,
  which in-memory heartbeat tracking could not).

Limitation (v1): patrol only inspects each session's *latest* run. Events lost
for an older run — while the control plane was down for it but back up for a
later one — are not recovered here; the agent queue still advances and only
that older run's user-visible reply is missed.
"""

import asyncio
import logging
from datetime import datetime, timezone

from control_plane import db
from control_plane.errors import Unavailable
from control_plane.webhooks import _route  # single source of truth for agent-event routing
from common import clock
from common.models import Envelope

log = logging.getLogger("control_plane")

# run statuses after which the agent produces no further events for that run
TERMINAL_RUN_STATUS = ("succeeded", "failed", "cancelled", "interrupted")


class Reconciler:
    def __init__(self, hub):
        self.hub = hub
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self.hub.s.reconcile_interval > 0:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.hub.s.reconcile_interval)
            try:
                await self.patrol_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("reconcile patrol failed")

    # --- patrol -------------------------------------------------------------------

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
        """Replay one terminal run's not-yet-seen events into the inbox.

        Returns True when at least one event was enqueued (the run had events
        the webhook path never delivered).
        """
        hub = self.hub
        cur = await self._cursor(session_id)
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
            env = Envelope(event_id=ev["event_id"], type=ev["type"],
                           ts=datetime.fromtimestamp(ev["ts"], tz=timezone.utc),
                           data=ev["payload"])
            await _route(hub, "agent", env, ev["payload"], session_id=session_id, run_id=run_id)
            enqueued += 1
        if max_seq > after_seq:
            await self._set_cursor(session_id, run_id, max_seq)
        return enqueued > 0

    # --- cursor -------------------------------------------------------------------

    async def _cursor(self, session_id: str):
        return await db.fetchone(
            self.hub.conn, "SELECT * FROM reconcile_cursors WHERE session_id=?", (session_id,))

    async def _set_cursor(self, session_id: str, run_id: str, seq: int) -> None:
        async with db.tx(self.hub.conn):
            await db.run(
                self.hub.conn,
                "INSERT INTO reconcile_cursors(session_id,last_run_id,last_seq,updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                "last_run_id=excluded.last_run_id, last_seq=excluded.last_seq, "
                "updated_at=excluded.updated_at",
                session_id, run_id, seq, clock.now())