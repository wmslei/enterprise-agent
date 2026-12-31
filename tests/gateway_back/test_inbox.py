"""gateway_back inbox unit tests: per-user consumption isolation.

Regression: a single global consumption lock serialized every user, so one
user's slow dispatch (e.g. agent post_message retries) blocked all other
users' events. Consumption must stay strictly ordered per user while
different users process in parallel.
"""

import asyncio

import pytest

from gateway_back import db
from gateway_back.inbox import Inbox

pytestmark = pytest.mark.anyio


async def test_slow_user_does_not_block_other_user(tmp_path):
    conn = await db.connect(str(tmp_path / "back.db"))
    try:
        order: list[str] = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def dispatch(row, data):
            if row["agent_user_id"] == "u_slow":
                order.append("slow_start")
                started.set()
                await release.wait()
                order.append("slow_end")
            else:
                order.append("fast")

        inbox = Inbox(conn, dispatch)
        await inbox.enqueue("front", "e_slow", "inbound.message", "u_slow", {})
        await asyncio.wait_for(started.wait(), timeout=2)  # slow dispatch is stuck
        await inbox.enqueue("front", "e_fast", "inbound.message", "u_fast", {})

        # The fast user's event must reach 'done' while u_slow is still stuck.
        for _ in range(100):
            row = await db.fetchone(conn, "SELECT status FROM inbox WHERE event_id='e_fast'")
            if row["status"] == "done":
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("fast user was blocked by the slow user's dispatch")

        release.set()
        await inbox.shutdown()
        assert order == ["slow_start", "fast", "slow_end"]
    finally:
        await conn.close()