"""run_events write + replay (docs/07 §4). Writers must call emit() inside db.tx so that
state changes and events commit together."""

import json

import aiosqlite

from agent_core import db
from common import clock
from common.ids import new_id


class EventStore:
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn

    async def emit(self, run_id: str, session_id: str, type_: str, payload: dict) -> int:
        """Append one event to the run and queue it for webhook delivery. Must run inside db.tx."""
        row = await db.fetchone(self.conn, "SELECT COALESCE(MAX(seq),0) AS m FROM run_events WHERE run_id=?",
                                (run_id,))
        seq = row["m"] + 1
        now = clock.now()
        await db.run(self.conn, "INSERT INTO run_events(run_id,seq,type,payload_json,ts) VALUES(?,?,?,?,?)",
                     run_id, seq, type_, json.dumps(payload, ensure_ascii=False), now)
        await db.run(
            self.conn,
            "INSERT INTO event_outbox(event_id,run_id,seq,type,payload_json,next_attempt_at,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            new_id("evt"), run_id, seq, type_, json.dumps(payload, ensure_ascii=False), now, now)
        return seq

    async def replay(self, run_id: str, after_seq: int = 0) -> list[dict]:
        # event_id comes from event_outbox (run_events has no id column); both are
        # written 1:1 in the same tx by emit(), so the join is total for our rows.
        rows = await db.fetchall(
            self.conn,
            "SELECT o.event_id, e.seq, e.type, e.payload_json, e.ts FROM run_events e "
            "JOIN event_outbox o ON o.run_id = e.run_id AND o.seq = e.seq "
            "WHERE e.run_id=? AND e.seq>? ORDER BY e.seq",
            (run_id, after_seq))
        return [{"event_id": r["event_id"], "run_id": run_id, "seq": r["seq"], "type": r["type"],
                 "payload": json.loads(r["payload_json"]), "ts": r["ts"]} for r in rows]
