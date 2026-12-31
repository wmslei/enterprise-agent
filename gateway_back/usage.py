"""Token usage ledger and daily quota (docs/05 §12.4, docs/13 §8).

The agent reports usage on terminal run events; back books one ledger row per
terminal event (keyed by event_id, so replays are idempotent) and answers
quota questions before a message is forwarded to the agent (docs/13 §8 step 3).
v1 counts tokens only — no cost pricing, no per-model routing.
"""

import logging
from datetime import datetime

from gateway_back import db
from common import clock

log = logging.getLogger("gateway_back")


def today() -> str:
    return datetime.fromtimestamp(clock.now()).strftime("%Y-%m-%d")


class UsageService:
    def __init__(self, conn, settings):
        self.conn = conn
        self.s = settings

    async def tenant_of(self, agent_user_id: str) -> str:
        """Authoritative tenant of a user: back's own agent_users row (docs/14
        §5 — the header is a passthrough, the stored row is the authority).
        Public because the quota gate must use it too, not the event payload."""
        r = await db.fetchone(self.conn, "SELECT tenant_id FROM agent_users WHERE agent_user_id=?",
                              (agent_user_id,))
        return (r["tenant_id"] if r else None) or "default"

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
        tenant_id = await self.tenant_of(agent_user_id)
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT OR REPLACE INTO usage_records(event_id,agent_user_id,session_id,run_id,day,model,"
                "input_tokens,output_tokens,llm_calls,tool_calls,created_at,tenant_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                event_id, agent_user_id, session_id, run_id, today(), model,
                num("input_tokens"), num("output_tokens"), num("llm_calls"), num("tool_calls"), clock.now(),
                tenant_id)

    async def day_tokens(self, agent_user_id: str, day: str | None = None) -> int:
        row = await db.fetchone(
            self.conn,
            "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS t FROM usage_records "
            "WHERE agent_user_id=? AND day=?",
            (agent_user_id, day or today()))
        return row["t"]

    async def tenant_day_tokens(self, tenant_id: str, day: str | None = None) -> int:
        """Whole-tenant spend for the day (docs/14 §4.3: usage computed per
        tenant, independent of any one user)."""
        row = await db.fetchone(
            self.conn,
            "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS t FROM usage_records "
            "WHERE tenant_id=? AND day=?",
            (tenant_id, day or today()))
        return row["t"]

    async def exceeded(self, agent_user_id: str, tenant_id: str | None = None) -> bool:
        """True when the user (or their tenant) hit today's quota (0 = unlimited).
        Two independent ceilings (docs/14 §4.3): the per-user `daily_token_quota`
        and the per-tenant `tenant_daily_token_quotas[tenant]` (whole-tenant
        daily spend). Either at/over quota blocks the message."""
        quota = self.s.daily_token_quota
        if quota > 0 and await self.day_tokens(agent_user_id) >= quota:
            return True
        tquota = (self.s.tenant_daily_token_quotas or {}).get(tenant_id or "default", 0)
        if tquota > 0 and await self.tenant_day_tokens(tenant_id or "default") >= tquota:
            return True
        return False