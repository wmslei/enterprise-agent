"""Token usage ledger and daily quota tests (docs/05 §12.4, docs/08 §4.6)."""

import aiosqlite
import pytest

from control_plane import db

pytestmark = pytest.mark.anyio

USAGE = {"model": "test-model", "input_tokens": 100, "output_tokens": 20,
         "llm_calls": 1, "tool_calls": 0}
QUOTA_TEXT = "今日用量已达上限，请明天再试。"


async def bound_with_session(env, uid="zhangsan"):
    """Bind a user and send one message so the session exists and the fake agent is warm."""
    await env.bind(uid)
    agent_uid = env.users[uid]
    await env.message(uid, "hi")
    await env.settle()
    session_id = await env.hub.sessions.get(agent_uid)
    assert session_id
    return agent_uid, session_id


async def test_terminal_event_records_ledger(env):
    agent_uid, session_id = await bound_with_session(env)
    await env.agent_event("run.succeeded", {"usage": USAGE}, session_id=session_id)
    await env.settle()
    row = await db.fetchone(env.hub.conn, "SELECT * FROM usage_records")
    assert row["agent_user_id"] == agent_uid and row["session_id"] == session_id
    assert row["run_id"] == "run_1"  # attribution comes from the event envelope
    assert (row["input_tokens"], row["output_tokens"]) == (100, 20)
    assert row["llm_calls"] == 1 and row["tool_calls"] == 0 and row["model"] == "test-model"
    assert await env.hub.usage.day_tokens(agent_uid) == 120


async def test_ledger_record_is_idempotent(env):
    await env.bind("zhangsan")
    agent_uid = env.users["zhangsan"]
    await env.hub.usage.record("evt_x", agent_uid, "sess_x", "run_x", USAGE)
    await env.hub.usage.record("evt_x", agent_uid, "sess_x", "run_x", USAGE)  # replay of the same event
    assert (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM usage_records"))["c"] == 1


async def test_quota_fast_path_blocks_run(env):
    agent_uid, session_id = await bound_with_session(env)
    await env.hub.usage.record("evt_q", agent_uid, session_id, "run_q", USAGE)
    env.hub.s.daily_token_quota = 120  # spend == quota -> exceeded (>=)
    env.agent.messages.clear()

    await env.message("zhangsan", "hello again")
    await env.settle()
    assert env.agent.messages == []  # fast path: nothing is forwarded to the agent
    assert env.conn.texts(agent_uid).count(QUOTA_TEXT) == 1

    # throttled: further messages inside notice_interval get no extra reply
    await env.message("zhangsan", "again")
    await env.settle()
    assert env.conn.texts(agent_uid).count(QUOTA_TEXT) == 1


async def test_quota_boundary_below_allows_run(env):
    agent_uid, session_id = await bound_with_session(env)
    await env.hub.usage.record("evt_q", agent_uid, session_id, "run_q", USAGE)
    env.hub.s.daily_token_quota = 121  # spend < quota
    assert not await env.hub.usage.exceeded(agent_uid)
    env.agent.messages.clear()
    await env.message("zhangsan", "hello")
    await env.settle()
    assert len(env.agent.messages) == 1


async def test_unlimited_by_default(env):
    agent_uid, _ = await bound_with_session(env)
    await env.hub.usage.record("evt_q", agent_uid, "", "run_q", USAGE)
    assert env.hub.s.daily_token_quota == 0
    assert not await env.hub.usage.exceeded(agent_uid)
    assert await env.hub.usage.day_tokens(agent_uid) == 120


async def test_existing_db_gets_attribution_columns(tmp_path):
    """A DB created before run_id/session_id existed is migrated on connect."""
    path = str(tmp_path / "old.db")
    old = await aiosqlite.connect(path)
    await old.execute(
        "CREATE TABLE inbox(id INTEGER PRIMARY KEY, source TEXT, event_id TEXT, type TEXT,"
        " agent_user_id TEXT, payload_json TEXT, status TEXT, received_at REAL)")
    await old.commit()
    await old.close()

    conn = await db.connect(path)
    try:
        cols = {r[1] for r in await conn.execute_fetchall("PRAGMA table_info(inbox)")}
        assert {"run_id", "session_id"} <= cols
    finally:
        await conn.close()