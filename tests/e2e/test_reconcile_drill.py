"""Webhook-loss reconciliation drill (docs/05 §5.5, Phase C acceptance).

The agent -> gateway-back webhook is blackholed (a port nothing listens on), so
run events are never delivered through the normal path. Gateway-back's
reconcile patrol (docs/13 §5.4) must still recover the user-visible reply by
replaying the terminal run through the inbox. This is the "模拟 webhook 丢失的
对账演练" from docs/06 Phase C acceptance.
"""
import socket
import sqlite3
import time

import pytest

from tests.e2e import helpers as h
from tests.harness import FourServices


@pytest.fixture()
def lossy_services(tmp_path):
    # Reserve a port by binding (not listening) and keeping the socket open: the
    # agent's webhook POSTs get connection-refused, so events are lost, and no
    # other service can grab the port mid-test.
    blackhole = socket.socket()
    blackhole.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{blackhole.getsockname()[1]}/webhooks/agent"
    try:
        with FourServices(str(tmp_path),
                          agent_overrides={"agent_webhook": url},
                          back_overrides={"reconcile_interval": 0.5}) as s:
            yield s
    finally:
        blackhole.close()


def _sent_event_count(agent_db: str) -> int:
    """Rows the agent believes it delivered; must stay 0 while the webhook is lost."""
    for _ in range(20):
        try:
            con = sqlite3.connect(f"file:{agent_db}?mode=ro", uri=True, timeout=2)
            try:
                return con.execute(
                    "SELECT COUNT(*) FROM event_outbox WHERE status='sent'").fetchone()[0]
            finally:
                con.close()
        except sqlite3.OperationalError:
            time.sleep(0.2)
    raise AssertionError("agent DB locked")


def test_webhook_loss_recovered_by_reconcile_patrol(lossy_services):
    s = lossy_services
    ws, _ = h.bind_user(s, "e2e_drill", "zhangsan")
    try:
        # The agent runs and finishes, but its message.completed webhook is lost.
        # Only the reconcile patrol can deliver this reply.
        ws.send("你好")
        reply = ws.recv_message(timeout=30, pred=lambda f: "演示模式" in f.get("text", ""))
        assert reply["text"]
    finally:
        ws.close()

    # Canary: prove the webhook path really was broken — no agent event was ever
    # marked delivered. The reply above could only have come from the patrol replay.
    assert _sent_event_count(f"{s.tmpdir}/agent_core.db") == 0