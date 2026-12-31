"""gateway_back outbox unit tests: successful rows must be marked sent.

Regression: update/action rows that succeeded at front/panel were left
status='pending', so process_due re-fetched and re-sent them forever
(observed as a PUT /messages/{ref} flood against front in manual testing).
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