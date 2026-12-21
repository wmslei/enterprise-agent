"""agent_user <-> session mapping (docs/08 §4.1). v1: one session per user."""

import asyncio
import logging

from control_plane import db
from control_plane.errors import Unavailable
from common import clock
from common.ids import new_id

log = logging.getLogger("control_plane")


class Sessions:
    def __init__(self, conn, hub):
        self.conn = conn
        self.hub = hub

    async def ensure(self, agent_user_id: str) -> str:
        row = await db.fetchone(self.conn, "SELECT session_id FROM user_sessions WHERE agent_user_id=?",
                                (agent_user_id,))
        if row:
            return row["session_id"]
        session_id = new_id("sess")
        now = clock.now()
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT OR IGNORE INTO user_sessions(agent_user_id,session_id,created_at,updated_at) "
                "VALUES(?,?,?,?)", agent_user_id, session_id, now, now)
            row = await db.fetchone(self.conn, "SELECT session_id FROM user_sessions WHERE agent_user_id=?",
                                    (agent_user_id,))
        return row["session_id"]

    async def get(self, agent_user_id: str) -> str | None:
        row = await db.fetchone(self.conn, "SELECT session_id FROM user_sessions WHERE agent_user_id=?",
                                (agent_user_id,))
        return row["session_id"] if row else None

    async def by_session(self, session_id: str) -> str | None:
        row = await db.fetchone(self.conn, "SELECT agent_user_id FROM user_sessions WHERE session_id=?",
                                (session_id,))
        return row["agent_user_id"] if row else None

    async def delete(self, agent_user_id: str) -> None:
        """Drop the user's session (compliance: disable/unbind must delete history).

        The agent answers 409 while a run is active; retry with backoff, then give up
        (the run ends soon and the next lifecycle event retries; audit records failures).
        """
        session_id = await self.get(agent_user_id)
        if not session_id:
            return
        for attempt, delay in enumerate((0, 1, 2, 4)):
            if delay:
                await asyncio.sleep(delay)
            try:
                status, _ = await self.hub.agent.delete_session(session_id)
            except Unavailable:
                status = 503
            if status == 200:
                async with db.tx(self.conn):
                    await db.run(self.conn, "DELETE FROM user_sessions WHERE agent_user_id=?", (agent_user_id,))
                return
            if status in (409, 503) and attempt < 3:  # busy run or agent unreachable: retry
                continue
            await self.hub.audit.write(agent_user_id, "hub", "session.delete_failed", session_id,
                                       {"status": status})
            log.warning("session delete for %s failed: http %s", agent_user_id, status)
            return