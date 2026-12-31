"""gateway_back outbox unit tests: sent-state bookkeeping and retry semantics.

Regressions covered:
- update/action rows that succeeded at front/panel were left status='pending',
  so process_due re-fetched and re-sent them forever (observed as a
  PUT /messages/{ref} flood against front in manual testing).
- send rows answered HTTP 200 with body status='failed' (nothing delivered on
  any channel) were marked sent and silently lost; they must retry and
  eventually dead-letter (docs/13 §5: back tracks the sync delivered/failed).
"""

import pytest

from common.models import ActionContext, ActionInvoked
from gateway_back import db
from gateway_back.outbox import Outbox

pytestmark = pytest.mark.anyio


class FakeFront:
    def __init__(self):
        self.sends = []
        self.updates = []

    async def send(self, payload):
        self.sends.append(payload)
        return 200, {"message_ref": "mr_fake"}

    async def update(self, message_ref, payload):
        self.updates.append((message_ref, payload))
        return 200, {}


class FakePanel:
    def __init__(self):
        self.calls = []

    async def action_invoked(self, payload):
        self.calls.append(payload)
        return 200, {}


class FailedFront(FakeFront):
    """front answers HTTP 200 but reports the send failed on every channel."""

    async def send(self, payload):
        self.sends.append(payload)
        return 200, {"message_ref": "mr_fake", "status": "failed",
                     "deliveries": [{"channel": "feishu", "status": "failed", "error": "boom"}]}


async def test_failed_send_not_marked_sent_and_dead_letters(tmp_path):
    conn = await db.connect(str(tmp_path / "back.db"))
    try:
        front = FailedFront()
        ob = Outbox(conn, front, FakePanel())
        mid = await ob.send("u_1", {"type": "text", "text": "hi"})
        assert await ob.process_due() == 1
        row = await db.fetchone(
            conn, "SELECT status, attempts, last_error FROM outbox WHERE msg_id=?", mid)
        assert row["status"] == "pending"  # a failed send must not be marked sent
        assert row["attempts"] == 1
        assert "boom" in row["last_error"]
        assert await ob.process_due() == 0  # backoff scheduled, nothing due yet
        # exhaust the remaining retries -> dead letter with visibility
        for _ in range(7):
            await db.run(conn, "UPDATE outbox SET next_attempt_at=0 WHERE msg_id=?", mid)
            assert await ob.process_due() == 1
        row = await db.fetchone(conn, "SELECT status FROM outbox WHERE msg_id=?", mid)
        assert row["status"] == "dead"
        assert len(front.sends) == 8
    finally:
        await conn.close()


async def test_update_marked_sent_no_reflood(tmp_path):
    conn = await db.connect(str(tmp_path / "back.db"))
    try:
        front = FakeFront()
        ob = Outbox(conn, front, FakePanel())
        # Simulate an already-delivered message (message_records written by _sent).
        await db.run(
            conn,
            "INSERT INTO message_records(message_ref,msg_id,agent_user_id,last_seq,created_at) "
            "VALUES(?,?,?,?,?)",
            "mr_1", "m_1", "u_1", 1, 0.0)
        mid = await ob.update("u_1", "m_1", {"type": "text", "text": "v2"})
        assert mid
        assert await ob.process_due() == 1
        assert len(front.updates) == 1
        # The row must no longer be pending: a second drain must not re-PUT.
        assert await ob.process_due() == 0
        assert len(front.updates) == 1
        row = await db.fetchone(conn, "SELECT status FROM outbox WHERE msg_id=?", mid)
        assert row["status"] == "sent"
    finally:
        await conn.close()


async def test_action_marked_sent_no_redelivery(tmp_path):
    conn = await db.connect(str(tmp_path / "back.db"))
    try:
        panel = FakePanel()
        ob = Outbox(conn, FakeFront(), panel)
        action = ActionInvoked(agent_user_id="u_1", action_token="tok", action_id="act_1",
                               context=ActionContext(conversation_id="c_1", message_ref="mr_1"))
        mid = await ob.send_action("u_1", action)
        assert mid
        assert await ob.process_due() == 1
        assert len(panel.calls) == 1
        assert await ob.process_due() == 0
        assert len(panel.calls) == 1
        row = await db.fetchone(conn, "SELECT status FROM outbox WHERE msg_id=?", mid)
        assert row["status"] == "sent"
    finally:
        await conn.close()