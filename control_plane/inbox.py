import asyncio
import json

import aiosqlite

from control_plane import db
from control_plane.audit import Audit
from common import clock


class Inbox:
    """Durable event queue with one serial consumer per agent_user. Handlers are fast and never wait for a run."""

    def __init__(self, conn: aiosqlite.Connection, audit: Audit, dispatch):
        self.conn = conn
        self.audit = audit
        self.dispatch = dispatch  # async (row, payload) -> None
        self.consumers: dict[str, asyncio.Task] = {}

    # --- write side (called from webhooks) ------------------------------------------

    async def seen(self, source: str, event_id: str) -> bool:
        return await db.fetchone(
            self.conn,
            "SELECT 1 FROM inbox WHERE source=? AND event_id=? LIMIT 1", (source, event_id)) is not None

    async def enqueue(self, source: str, event_id: str, type_: str, uid: str | None, payload: dict,
                      status: str = "pending", run_id: str | None = None,
                      session_id: str | None = None) -> None:
        # run_id/session_id persist the agent event's attribution so consumers
        # (and restart recovery) see the event's true origin, not a re-derivation.
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO inbox(source,event_id,type,agent_user_id,run_id,session_id,payload_json,"
                "status,received_at) VALUES(?,?,?,?,?,?,?,?,?)",
                source, event_id, type_, uid, run_id, session_id,
                json.dumps(payload, ensure_ascii=False), status, clock.now())
        if status == "pending" and uid:
            await self.kick(uid)

    async def ignore_pending(self, uid: str, types_prefix: tuple[str, ...]) -> None:
        """Mark a user's not-yet-processed events ignored (used when the account is disabled)."""
        rows = await db.fetchall(
            self.conn,
            "SELECT id,type FROM inbox WHERE agent_user_id=? AND status='pending'", (uid,))
        async with db.tx(self.conn):
            for r in rows:
                if r["type"].startswith(types_prefix):
                    await db.run(self.conn, "UPDATE inbox SET status='ignored', processed_at=? WHERE id=?",
                                 clock.now(), r["id"])

    # --- consume side ---------------------------------------------------------------

    async def kick(self, uid: str) -> None:
        t = self.consumers.get(uid)
        if t is None or t.done():
            self.consumers[uid] = asyncio.create_task(self._consume(uid))

    async def _consume(self, uid: str) -> None:
        while True:
            row = await db.fetchone(
                self.conn,
                "SELECT * FROM inbox WHERE agent_user_id=? AND status='pending' ORDER BY id LIMIT 1", (uid,))
            if not row:
                return
            async with db.tx(self.conn):
                await db.run(self.conn, "UPDATE inbox SET status='processing' WHERE id=?", (row["id"],))
            status, error = "done", None
            try:
                await self.dispatch(row, json.loads(row["payload_json"]))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # known gap in phase 1: failed events are not retried
                status, error = "failed", f"{type(e).__name__}: {e}"[:300]
                await self.audit.write(uid, "core", "inbox.failed", row["type"], {"error": type(e).__name__})
            async with db.tx(self.conn):
                await db.run(self.conn, "UPDATE inbox SET status=?, processed_at=?, error=? WHERE id=?",
                             status, clock.now(), error, row["id"])

    async def recover(self) -> None:
        """At startup: `processing` rows were interrupted; handlers are idempotent so rerun them."""
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE inbox SET status='pending' WHERE status='processing'")
        rows = await db.fetchall(
            self.conn,
            "SELECT DISTINCT agent_user_id FROM inbox WHERE status='pending' AND agent_user_id IS NOT NULL")
        for r in rows:
            await self.kick(r["agent_user_id"])

    async def drain(self) -> None:
        while True:
            tasks = [t for t in self.consumers.values() if not t.done()]
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        for t in self.consumers.values():
            t.cancel()
        await asyncio.gather(*self.consumers.values(), return_exceptions=True)
