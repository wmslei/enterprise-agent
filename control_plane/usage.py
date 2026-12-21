"""Token usage ledger and daily quota (docs/05 §12.4, docs/08 §4.6).

The agent reports usage on terminal run events; the hub books one ledger row
per terminal event (keyed by event_id, so replays are idempotent) and answers
quota questions before a message is forwarded to the agent (fast path §5.4).
v1 counts tokens only — no cost pricing, no per-model routing.
"""

import logging
from datetime import datetime

from control_plane import db
from common import clock

log = logging.getLogger("control_plane")


def today() -> str:
    return datetime.fromtimestamp(clock.now()).strftime("%Y-%m-%d")


class UsageService:
    def __init__(self, conn, settings):
        self.conn = conn
        self.s = settings

    async def record(self, event_id: str, agent_user_id: str, session_id: str, run_id: str,
                     usage: dict) -> None:
        """One ledger row per terminal event that carried a usage payload."""
        def num(key: str) -> int:
            try:
                return max(0, int(usage.get(key) or 0))
            except (TypeError, ValueError):
                return 0

        model = usage.get("model")
        model = model if isinstance(model, str) and model else None
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT OR REPLACE INTO usage_records(event_id,agent_user_id,session_id,run_id,day,model,"
                "input_tokens,output_tokens,llm_calls,tool_calls,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                event_id, agent_user_id, session_id, run_id, today(), model,
                num("input_tokens"), num("output_tokens"), num("llm_calls"), num("tool_calls"), clock.now())

    async def day_tokens(self, agent_user_id: str, day: str | None = None) -> int:
        row = await db.fetchone(
            self.conn,
            "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS t FROM usage_records "
            "WHERE agent_user_id=? AND day=?",
            (agent_user_id, day or today()))
        return row["t"]

    async def exceeded(self, agent_user_id: str) -> bool:
        """True when the user's token spend for today is at/over the quota (0 = unlimited)."""
        quota = self.s.daily_token_quota
        if quota <= 0:
            return False
        return await self.day_tokens(agent_user_id) >= quota