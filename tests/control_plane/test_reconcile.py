"""Control-plane reconciliation patrol (docs/05 §5.5, docs/08 §4.3).

Webhook delivery can be lost; the patrol is the backstop that replays terminal
runs through the normal inbox path. These tests drive ``Reconciler.patrol_once``
directly against a FakeAgent that reports a latest run + replayable events.
"""

import pytest

from common import clock

pytestmark = pytest.mark.anyio

# The agent echoes back the SendContext-shaped context the control plane gave it
# (docs/07 §3): conversation_id / reply_to / channel_metadata, no `scope`.
CTX = {"conversation_id": "c1", "reply_to": "mr_x", "channel_metadata": {}}


def _ev(seq: int, type_: str, payload: dict) -> dict:
    return {"event_id": f"evt_{seq}", "run_id": "run_1", "seq": seq,
            "type": type_, "payload": payload, "ts": clock.now()}


def _completed(text: str) -> dict:
    return _ev(2, "message.completed", {"message": {"type": "text", "text": text}, "context": CTX})


async def _setup(env, *, last_run):
    """Bind a user, create their agent session, and point FakeAgent at a terminal run."""
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    session_id = await env.hub.sessions.ensure(uid)
    env.agent.last_runs[session_id] = last_run
    return uid, session_id


# --- patrol happy path ----------------------------------------------------------------


async def test_patrol_replays_terminal_run_to_user(env):
    uid, session_id = await _setup(env, last_run={"run_id": "run_1", "status": "succeeded"})
    env.agent.run_events["run_1"] = [
        _ev(1, "run.started", {}),
        _completed("你好"),
        _ev(3, "run.succeeded", {}),
    ]

    reconciled = await env.hub.reconciler.patrol_once()
    assert reconciled == 1

    await env.settle()
    assert "你好" in env.conn.texts(uid)

    cur = await env.hub.reconciler._cursor(session_id)
    assert cur is not None and cur["last_run_id"] == "run_1" and cur["last_seq"] == 3


# --- non-terminal runs are skipped ----------------------------------------------------


async def test_patrol_skips_non_terminal_run(env):
    uid, session_id = await _setup(env, last_run={"run_id": "run_1", "status": "running"})
    env.agent.run_events["run_1"] = [_completed("late")]

    assert await env.hub.reconciler.patrol_once() == 0
    await env.settle()
    assert env.conn.texts(uid) == []
    assert await env.hub.reconciler._cursor(session_id) is None


# --- dedupe: replaying an already-delivered run is a no-op ---------------------------


async def test_reconcile_is_idempotent(env):
    uid, session_id = await _setup(env, last_run={"run_id": "run_1", "status": "succeeded"})
    env.agent.run_events["run_1"] = [_ev(1, "run.started", {}), _completed("hi"),
                                     _ev(3, "run.succeeded", {})]

    assert await env.hub.reconciler.patrol_once() == 1
    await env.settle()
    assert env.conn.texts(uid) == ["hi"]

    # second pass: inbox already holds every event, cursor already at seq 3
    assert await env.hub.reconciler.patrol_once() == 0
    await env.settle()
    assert env.conn.texts(uid) == ["hi"]


# --- partial loss resumes from the cursor --------------------------------------------


async def test_reconcile_resumes_from_cursor(env):
    uid, session_id = await _setup(env, last_run={"run_id": "run_1", "status": "failed"})
    env.agent.run_events["run_1"] = [_ev(1, "run.started", {}), _completed("resumed"),
                                     _ev(3, "run.failed", {"error": {"code": "x", "message": ""}})]
    # webhook delivered seq 1 before the cursor was recorded
    await env.hub.reconciler._set_cursor(session_id, "run_1", 1)

    assert await env.hub.reconciler.reconcile_run(session_id, "run_1") is True
    await env.settle()
    assert "resumed" in env.conn.texts(uid)

    cur = await env.hub.reconciler._cursor(session_id)
    assert cur["last_seq"] == 3