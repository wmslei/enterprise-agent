"""Run lifecycle tests for the pure execution plane (docs/07 §4)."""

import asyncio
import json

import pytest

from agent_core import db
from agent_core.config import Settings
from agent_core.core import Agent
from agent_core.llm.base import LLMError, LLMResponse, LLMUsage, ToolCall
from agent_core.llm.mock import MockLLM, call, text
from agent_core.session import Session
from common.models import AgentMessageIn

pytestmark = pytest.mark.anyio


def msg(text_, key, context=None):
    return AgentMessageIn(text=text_, idempotency_key=key, context=context)


async def events_of(agent, run_id):
    rows = await db.fetchall(agent.conn,
                             "SELECT seq,type,payload_json FROM run_events WHERE run_id=? ORDER BY seq",
                             (run_id,))
    return [(r["type"], json.loads(r["payload_json"])) for r in rows]


async def test_simple_reply_goes_to_original_context(settings):
    llm = MockLLM(script=[text("你好，张三")])
    a = await Agent.create(settings, llm=llm)
    try:
        status, body = await a.runs.submit("s1", msg("你好", "k1", context={"conversation_id": "c1"}))
        assert status == 202
        await a.runs.drain()

        run = await db.fetchone(a.conn, "SELECT status,steps FROM runs WHERE run_id=?", (body["run_id"],))
        assert run["status"] == "succeeded" and run["steps"] == 1
        evs = await events_of(a, body["run_id"])
        assert [t for t, _ in evs] == ["run.queued", "run.started", "message.completed", "run.succeeded"]
        payload = dict(evs)[ "message.completed"]
        assert payload["message"] == {"type": "text", "text": "你好，张三"}
        # context echoed back verbatim; the queue injects tenant_id (docs/14 T1)
        assert payload["context"] == {"conversation_id": "c1", "tenant_id": "default"}

        # session remembers the exchange; the second turn sees it
        llm.script.append(text("ok"))
        await a.runs.submit("s1", msg("再来", "k2"))
        await a.runs.drain()
        hist = [m["content"] for m in llm.calls[-1][0] if m["role"] in ("user", "assistant")]
        assert "你好" in hist and "你好，张三" in hist
    finally:
        await a.stop()


async def test_one_run_at_a_time_and_queued_messages(settings):
    gate = asyncio.Event()
    running = {"now": 0, "max": 0}
    entered = asyncio.Event()

    async def handler(messages, tools):
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        if not entered.is_set():
            entered.set()
            await gate.wait()
        running["now"] -= 1
        return text("r")

    a = await Agent.create(settings, llm=MockLLM(default=handler))
    try:
        _, b1 = await a.runs.submit("s1", msg("第一条", "k1"))
        await entered.wait()
        _, b2 = await a.runs.submit("s1", msg("第二条", "k2"))
        _, b3 = await a.runs.submit("s1", msg("第三条", "k3"))
        for rid in (b2["run_id"], b3["run_id"]):
            row = await db.fetchone(a.conn, "SELECT status FROM runs WHERE run_id=?", (rid,))
            assert row["status"] == "queued"

        gate.set()
        await a.runs.drain()
        assert running["max"] == 1  # never two runs in one session at once
        for rid in (b1["run_id"], b2["run_id"], b3["run_id"]):
            row = await db.fetchone(a.conn, "SELECT status FROM runs WHERE run_id=?", (rid,))
            assert row["status"] == "succeeded"
        hist = [m["content"] for m in a.llm.calls[-1][0] if m["role"] == "user" and m["content"] in
                ("第一条", "第二条", "第三条")]
        assert hist == ["第一条", "第二条", "第三条"]  # FIFO order preserved
    finally:
        await a.stop()


async def test_queue_full_rejects_new_messages(settings):
    gate = asyncio.Event()

    async def handler(messages, tools):
        await gate.wait()
        return text("r")

    a = await Agent.create(settings, llm=MockLLM(default=handler))  # queue_max default 3
    try:
        _, b1 = await a.runs.submit("s1", msg("m1", "k1"))  # becomes running
        await asyncio.sleep(0.05)  # let the worker claim it
        for i in range(2, 5):  # fill the queue: 3 pending
            status, _ = await a.runs.submit("s1", msg(f"m{i}", f"k{i}"))
            assert status == 202
        status, body = await a.runs.submit("s1", msg("m5", "k5"))
        assert status == 429 and body["error"]["code"] == "queue_full"

        gate.set()
        await a.runs.drain()
    finally:
        await a.stop()


async def test_idempotency_key_replays_same_run(settings):
    a = await Agent.create(settings, llm=MockLLM(script=[text("r1")]))
    try:
        s1, b1 = await a.runs.submit("s1", msg("你好", "same-key"))
        s2, b2 = await a.runs.submit("s1", msg("你好", "same-key"))
        assert (s1, s2) == (202, 202)
        assert b1["run_id"] == b2["run_id"] and b2.get("replayed") is True
        n = await db.fetchone(a.conn, "SELECT COUNT(*) AS c FROM runs")
        assert n["c"] == 1
        await a.runs.drain()
    finally:
        await a.stop()


async def test_step_limit_fails_run(settings):
    s = Settings(db_path=settings.db_path, background=False, run_max_steps=3,
                 mcp_servers_config="", jobs_servers_config="")
    a = await Agent.create(s, llm=MockLLM(default=lambda m, t: call("get_current_time")))
    try:
        _, body = await a.runs.submit("s1", msg("几点", "k1"))
        await a.runs.drain()
        run = await db.fetchone(a.conn, "SELECT status,steps,error FROM runs WHERE run_id=?",
                                (body["run_id"],))
        assert run["status"] == "failed" and run["error"] == "step_limit" and run["steps"] == 3
        evs = await events_of(a, body["run_id"])
        failed = dict(evs)["run.failed"]
        assert failed["error"]["code"] == "step_limit"
        assert failed["error"]["message"] == "处理时间过长，已中止"
    finally:
        await a.stop()


async def test_timeout_fails_run(settings):
    s = Settings(db_path=settings.db_path, background=False, run_timeout=0.3,
                 mcp_servers_config="", jobs_servers_config="")

    async def slow(messages, tools):
        await asyncio.sleep(5)
        return text("never")

    a = await Agent.create(s, llm=MockLLM(default=slow))
    try:
        _, body = await a.runs.submit("s1", msg("慢", "k1"))
        await a.runs.drain()
        run = await db.fetchone(a.conn, "SELECT status,error FROM runs WHERE run_id=?", (body["run_id"],))
        assert run["status"] == "failed" and run["error"] == "timeout"
        failed = dict(await events_of(a, body["run_id"]))["run.failed"]
        assert failed["error"]["message"] == "处理时间过长，已中止"
    finally:
        await a.stop()


async def test_llm_failure_is_generic_to_user(settings):
    async def boom(messages, tools):
        raise LLMError("boom")

    a = await Agent.create(settings, llm=MockLLM(default=boom))
    try:
        _, body = await a.runs.submit("s1", msg("你好", "k1"))
        await a.runs.drain()
        run = await db.fetchone(a.conn, "SELECT status,error FROM runs WHERE run_id=?", (body["run_id"],))
        assert run["status"] == "failed" and run["error"].startswith("llm:")
        failed = dict(await events_of(a, body["run_id"]))["run.failed"]
        assert "boom" not in failed["error"]["message"]  # internals never leak to the user
        assert failed["error"]["message"] == "抱歉，处理时出现问题，请稍后重试。"
    finally:
        await a.stop()


async def test_stale_running_interrupted_at_startup(settings):
    a1 = await Agent.create(settings, llm=MockLLM())
    try:
        await db.run(a1.conn, "INSERT INTO runs(run_id,session_id,status,input_text) "
                              "VALUES('run_stale','s1','running','x')")
    finally:
        await a1.stop()

    a2 = await Agent.create(settings, llm=MockLLM())
    try:
        await a2.start()
        row = await db.fetchone(a2.conn, "SELECT status FROM runs WHERE run_id='run_stale'")
        assert row["status"] == "interrupted"
        assert dict(await events_of(a2, "run_stale")) == {"run.interrupted": {}}
    finally:
        await a2.stop()


async def test_queued_runs_recover_on_restart(settings):
    a1 = await Agent.create(settings, llm=MockLLM(script=[text("r1")]))
    try:
        await db.run(a1.conn, "INSERT INTO runs(run_id,session_id,status,input_text) "
                              "VALUES('run_q','s9','queued','恢复的消息')")
    finally:
        await a1.stop()

    a2 = await Agent.create(settings, llm=MockLLM(script=[text("recovered")]))
    try:
        await a2.start()
        await a2.runs.drain()
        row = await db.fetchone(a2.conn, "SELECT status FROM runs WHERE run_id='run_q'")
        assert row["status"] == "succeeded"
    finally:
        await a2.stop()


async def test_sessions_do_not_see_each_other(settings):
    llm = MockLLM(script=[text("r-A"), text("r-B")])
    a = await Agent.create(settings, llm=llm)
    try:
        await a.runs.submit("sA", msg("A的私密内容", "kA"))
        await a.runs.submit("sB", msg("B的问题", "kB"))
        await a.runs.drain()
        b_calls = llm.calls[1][0]
        assert all("A的私密内容" not in str(m) for m in b_calls)
    finally:
        await a.stop()


async def test_compaction_summarizes_old_history(settings):
    s = Settings(db_path=settings.db_path, background=False, session_max_chars=5,
                 mcp_servers_config="", jobs_servers_config="")
    llm = MockLLM(script=[text("第一轮回复"), text("摘要：用户打了招呼"), text("第二轮回复")])
    a = await Agent.create(s, llm=llm)
    try:
        await a.runs.submit("s1", msg("你好", "k1"))
        await a.runs.drain()
        assert await a.session.summary("s1") == "摘要：用户打了招呼"
        # the summarized turn is replaced by the summary in later history
        await a.runs.submit("s1", msg("继续", "k2"))
        await a.runs.drain()
        hist = [m for m in llm.calls[-1][0] if m["role"] == "user"]
        assert any("摘要" in str(m["content"]) for m in hist)
        assert not any(m["content"] == "你好" for m in hist)
    finally:
        await a.stop()


async def test_heartbeat_emitted_during_long_run(settings):
    settings.heartbeat_interval = 0.05

    async def slow(messages, tools):
        await asyncio.sleep(0.3)  # long enough for several heartbeats to fire
        return text("done")

    a = await Agent.create(settings, llm=MockLLM(script=[slow]))
    try:
        _, body = await a.runs.submit("s1", msg("慢活", "k1"))
        await a.runs.drain()
        evs = [t for t, _ in await events_of(a, body["run_id"])]
        assert "run.heartbeat" in evs
        # heartbeats only appear between run.started and the terminal events
        i_start, i_done = evs.index("run.started"), evs.index("message.completed")
        hb = [i for i, t in enumerate(evs) if t == "run.heartbeat"]
        assert hb and all(i_start < i < i_done for i in hb)
        assert evs[-1] == "run.succeeded"
    finally:
        await a.stop()


async def test_no_heartbeat_when_interval_zero(settings):
    settings.heartbeat_interval = 0  # heartbeat disabled

    async def slow(messages, tools):
        await asyncio.sleep(0.2)
        return text("done")

    a = await Agent.create(settings, llm=MockLLM(script=[slow]))
    try:
        _, body = await a.runs.submit("s1", msg("慢活", "k1"))
        await a.runs.drain()
        evs = [t for t, _ in await events_of(a, body["run_id"])]
        assert "run.heartbeat" not in evs
        assert evs == ["run.queued", "run.started", "message.completed", "run.succeeded"]
    finally:
        await a.stop()


async def test_replay_returns_event_ids_and_pages(settings):
    a = await Agent.create(settings, llm=MockLLM(script=[text("r")]))
    try:
        _, body = await a.runs.submit("s1", msg("hi", "k1"))
        await a.runs.drain()
        run_id = body["run_id"]
        all_events = await a.runs.events.replay(run_id, 0)
        assert all_events
        # event_id is present (inbox dedupe key) and unique per event
        assert all(e["event_id"] for e in all_events)
        seqs = [e["seq"] for e in all_events]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
        # after_seq pagination skips already-delivered events
        rest = await a.runs.events.replay(run_id, seqs[0])
        assert [e["seq"] for e in rest] == seqs[1:]
        # replayed event_id matches the outbox row for the same (run, seq)
        row = await db.fetchone(a.conn, "SELECT event_id FROM event_outbox WHERE run_id=? AND seq=?",
                                 (run_id, seqs[0]))
        assert all_events[0]["event_id"] == row["event_id"]
    finally:
        await a.stop()


async def test_terminal_event_carries_usage(settings):
    llm = MockLLM(script=[LLMResponse(text="ok", usage=LLMUsage(input_tokens=12, output_tokens=5))])
    a = await Agent.create(settings, llm=llm)
    try:
        _, body = await a.runs.submit("s1", msg("hi", "k_usage"))
        await a.runs.drain()
        evs = await events_of(a, body["run_id"])
        usage = dict(evs)["run.succeeded"]["usage"]
        assert usage == {"model": None, "input_tokens": 12, "output_tokens": 5,
                         "llm_calls": 1, "tool_calls": 0}
    finally:
        await a.stop()


async def test_usage_accumulates_across_tool_steps(settings):
    llm = MockLLM(script=[
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_current_time", arguments={})],
                    usage=LLMUsage(input_tokens=10, output_tokens=2)),
        LLMResponse(text="done", usage=LLMUsage(input_tokens=20, output_tokens=3)),
    ])
    a = await Agent.create(settings, llm=llm)
    try:
        _, body = await a.runs.submit("s1", msg("几点了", "k_usage2"))
        await a.runs.drain()
        evs = await events_of(a, body["run_id"])
        usage = dict(evs)["run.succeeded"]["usage"]
        assert usage["llm_calls"] == 2 and usage["tool_calls"] == 1
        assert (usage["input_tokens"], usage["output_tokens"]) == (30, 5)
    finally:
        await a.stop()


async def test_tool_turns_persist_and_replay(settings):
    """Tool turns land in session_messages as paired rows and replay across
    runs (docs/05 §3 — full history, no loss on recovery)."""
    llm = MockLLM(script=[call("get_current_time"), text("现在是九点"), text("不客气")])
    a = await Agent.create(settings, llm=llm)
    try:
        await a.runs.submit("s1", msg("几点了", "k_tool1"))
        await a.runs.drain()
        rows = await db.fetchall(a.conn,
                                 "SELECT role FROM session_messages WHERE session_id='s1' ORDER BY id")
        # user turn first (persisted at run start), then the step's tool_calls
        # turn + result as one unit, then the final reply
        assert [r["role"] for r in rows] == ["user", "assistant", "tool", "assistant"]

        await a.runs.submit("s1", msg("谢谢", "k_tool2"))
        await a.runs.drain()
        msgs = llm.calls[-1][0]
        asst = [m for m in msgs if m["role"] == "assistant" and m.get("tool_calls")]
        tools = [m for m in msgs if m["role"] == "tool"]
        assert asst and len(tools) == 1
        assert tools[0]["tool_call_id"] == asst[0]["tool_calls"][0]["id"]
        assert "tool.get_current_time" in tools[0]["content"]
    finally:
        await a.stop()


async def test_compaction_never_splits_tool_pairs(settings):
    """The compaction cut must not strand a tool_calls turn from its results,
    nor leave orphan tool rows in the live half."""
    a = await Agent.create(settings, llm=MockLLM())
    try:
        sess = Session(a.conn, max_chars=1)  # force compaction
        await a.session.append("s1", "user", "问题一")
        await a.session.append_batch("s1", "r1", [
            ("assistant", {"text": None,
                           "tool_calls": [{"id": "c1", "name": "get_current_time", "arguments": {}}]}),
            ("tool", {"tool_call_id": "c1", "name": "get_current_time", "content": '{"time":"09:00"}'}),
        ])
        await a.session.append("s1", "user", "问题二")
        await a.session.append("s1", "assistant", "回答二")
        # 5 live rows: the naive cut at 2 would leave a dangling assistant
        # tool_calls; the whole group must be compacted together
        llm = MockLLM(script=[text("摘要要点")])
        assert await sess.maybe_compact("s1", llm) is True
        assert "get_current_time" in llm.calls[0][0][-1]["content"]  # structured row flattened into the summary prompt
        live = await db.fetchall(a.conn,
                                 "SELECT role FROM session_messages WHERE session_id='s1' AND compacted=0 ORDER BY id")
        assert [r["role"] for r in live] == ["user", "assistant"]
        hist = await sess.history("s1", "n1")
        assert any("摘要要点" in str(m["content"]) for m in hist)
        pending: set[str] = set()
        for m in hist:
            if m["role"] == "assistant" and m.get("tool_calls"):
                pending = {tc["id"] for tc in m["tool_calls"]}
            elif m["role"] == "tool":
                assert m["tool_call_id"] in pending  # every tool row stays paired
    finally:
        await a.stop()


async def test_failed_run_still_reports_usage(settings):
    def boom(messages, tools):
        raise LLMError("provider down")

    llm = MockLLM(script=[
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_current_time", arguments={})],
                    usage=LLMUsage(input_tokens=7, output_tokens=1)),
        boom,
    ])
    a = await Agent.create(settings, llm=llm)
    try:
        _, body = await a.runs.submit("s1", msg("hi", "k_usage3"))
        await a.runs.drain()
        evs = await events_of(a, body["run_id"])
        payload = dict(evs)["run.failed"]
        assert payload["error"]["code"].startswith("llm:")
        assert payload["usage"]["llm_calls"] == 1 and payload["usage"]["input_tokens"] == 7
    finally:
        await a.stop()
