import asyncio
import json
import sqlite3

from agent_core import db
from agent_core.audit import Audit
from common import clock


class Inbox:
    """Durable event queue with one serial consumer per agent_user. Handlers are fast and never wait for a run."""

    def __init__(self, conn: sqlite3.Connection, audit: Audit, dispatch):
        self.conn = conn
        self.audit = audit
        self.dispatch = dispatch  # async (row, payload) -> None
        self.consumers: dict[str, asyncio.Task] = {}

    # --- write side (called from webhooks) ------------------------------------------

    def seen(self, source: str, event_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM inbox WHERE source=? AND event_id=? LIMIT 1", (source, event_id)).fetchone() is not None

    def enqueue(self, source: str, event_id: str, type_: str, uid: str | None, payload: dict,
                status: str = "pending") -> None:
        with db.tx(self.conn):
            self.conn.execute(
                "INSERT INTO inbox(source,event_id,type,agent_user_id,payload_json,status,received_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (source, event_id, type_, uid, json.dumps(payload, ensure_ascii=False), status, clock.now()))
        if status == "pending" and uid:
            self.kick(uid)

    def ignore_pending(self, uid: str, types_prefix: tuple[str, ...]) -> None:
        """Mark a user's not-yet-processed events ignored (used when the account is disabled)."""
        rows = self.conn.execute(
            "SELECT id,type FROM inbox WHERE agent_user_id=? AND status='pending'", (uid,)).fetchall()
        with db.tx(self.conn):
            for r in rows:
                if r["type"].startswith(types_prefix):
                    self.conn.execute("UPDATE inbox SET status='ignored', processed_at=? WHERE id=?",
                                      (clock.now(), r["id"]))

    # --- consume side ---------------------------------------------------------------

    def kick(self, uid: str) -> None:
        t = self.consumers.get(uid)
        if t is None or t.done():
            self.consumers[uid] = asyncio.create_task(self._consume(uid))

    async def _consume(self, uid: str) -> None:
        while True:
            row = self.conn.execute(
                "SELECT * FROM inbox WHERE agent_user_id=? AND status='pending' ORDER BY id LIMIT 1", (uid,)).fetchone()
            if not row:
                return
            with db.tx(self.conn):
                self.conn.execute("UPDATE inbox SET status='processing' WHERE id=?", (row["id"],))
            status, error = "done", None
            try:
                await self.dispatch(row, json.loads(row["payload_json"]))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # known gap in phase 1: failed events are not retried
                status, error = "failed", f"{type(e).__name__}: {e}"[:300]
                self.audit.write(uid, "core", "inbox.failed", row["type"], {"error": type(e).__name__})
            with db.tx(self.conn):
                self.conn.execute("UPDATE inbox SET status=?, processed_at=?, error=? WHERE id=?",
                                  (status, clock.now(), error, row["id"]))

    def recover(self) -> None:
        """At startup: `processing` rows were interrupted; handlers are idempotent so rerun them."""
        with db.tx(self.conn):
            self.conn.execute("UPDATE inbox SET status='pending' WHERE status='processing'")
        for r in self.conn.execute(
                "SELECT DISTINCT agent_user_id FROM inbox WHERE status='pending' AND agent_user_id IS NOT NULL"):
            self.kick(r["agent_user_id"])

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
