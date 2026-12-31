"""Subagent tests (docs/12 §2.3, §8.4, §9, §11 — builtin subagent kind + delegate).

The parent and the subagent share one agent but get separate scripted LLMs
via RouterLLM (dispatch on the system prompt), so tool-call ordering between
the parent run and detached/delegated subagent runs stays deterministic.
"""

import asyncio
import json
import time

import pytest
from common import clock

from agent_core import db
from agent_core.llm.base import LLMResponse, ToolCall
from agent_core.llm.mock import MockLLM, call, text
from common.ids import new_id
from common.models import AgentMessageIn

pytestmark = pytest.mark.anyio

SID = "s_sub"
CTX = {"conversation_id": "c_sub", "reply_to": "m1", "channel_metadata": {}}


class RouterLLM:
    """Routes each chat() to a parent or subagent MockLLM by system prompt."""

    def __init__(self):
        self.parent = MockLLM()
        self.sub = MockLLM()
        self.calls: list[tuple[list[dict], list[ToolSpec]]] = []

    async def chat(self, messages, tools):
        self.calls.append(([dict(m) for m in messages], list(tools)))
        is_sub = bool(messages) and messages[0]["role"] == "system" \
            and messages[0]["content"].startswith("你是一个子代理")
        return await (self.sub if is_sub else self.parent).chat(messages, tools)


@pytest.fixture
async def sagent(agent):
    """The base fixture disables the job plane (job_url=""): discovery
    returns [] and create_job carries only the builtin subagent kind
    (§9.4)."""
    agent.llm = RouterLLM()
    yield agent
    # let any blocked/blocked-later detached run finish before teardown
    await agent.runs.drain()


def msg(text_, key, context=None):
    return AgentMessageIn(text=text_, idempotency_key=key, context=context)


async def submit(agent, text_, key, context=None):
    status, body = await agent.runs.submit(SID, msg(text_, key, context=context))
    assert status == 202
    return body["run_id"]


async def run_row(agent, run_id):
    return await db.fetchone(agent.conn, "SELECT * FROM runs WHERE run_id=?", (run_id,))


async def job_row(agent, job_id):
    return await db.fetchone(agent.conn, "SELECT * FROM jobs WHERE job_id=?", (job_id,))


async def events_of(agent, run_id):
    rows = await db.fetchall(agent.conn,
                             "SELECT type, payload_json FROM run_events WHERE run_id=? ORDER BY seq", (run_id,))
    return [(r["type"], json.loads(r["payload_json"])) for r in rows]


async def wait_status(agent, run_id, statuses, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = await run_row(agent, run_id)
        if row["status"] in statuses:
            return row
        await asyncio.sleep(0.01)
    raise AssertionError(f"run {run_id} never reached {statuses}")


async def all_runs(agent):
    rows = await db.fetchall(agent.conn, "SELECT * FROM runs ORDER BY rowid")
    return [dict(r) for r in rows]


# --- builtin kind: async subagent job -------------------------------------------------

async def test_subagent_job_full_cycle(sagent):
    """create_job(subagent) => detached run => job result => delivery run (§8.4, §6)."""
    sagent.llm.parent.script = [
        call("create_job", kind="subagent", args={"task": "整理周报"}),
        text("已提交，完成后通知你"),
    ]
    sagent.llm.sub.script = [text("周报已整理：3 项进展")]
    run_id = await submit(sagent, "帮我整理周报", "k1", context=CTX)
    await sagent.runs.drain()

    jobs = await db.fetchall(sagent.conn, "SELECT * FROM jobs")
    assert len(jobs) == 1
    job = jobs[0]
    assert job["kind"] == "subagent" and job["status"] == "succeeded"
    assert job["out_job_id"] is None  # builtin: no panel (§8.4)
    assert json.loads(job["result_json"]) == {"summary": "周报已整理：3 项进展"}

    runs = await all_runs(sagent)
    main, detached, delivery = runs[0], runs[1], runs[2]
    assert main["run_id"] == run_id and main["status"] == "succeeded"
    assert detached["origin_job_id"] == job["job_id"] and detached["status"] == "succeeded"
    assert detached["input_text"] == "整理周报"
    assert delivery["origin_job_id"] == job["job_id"] and delivery["status"] == "succeeded"
    assert "已完成" in delivery["input_text"] and "周报已整理" in delivery["input_text"]
    # delivery reuses origin context (§6); the queue injects tenant_id (docs/14 T1)
    assert json.loads(delivery["context_json"]) == {**CTX, "tenant_id": "default"}

    # the detached run never emits message.completed and was never queued (§8.4)
    evs = [t for t, _ in await events_of(sagent, detached["run_id"])]
    assert evs == ["run.started", "run.succeeded"]

    # subagent context is fresh: profile instructions + meta + task, no main history (§2.3)
    sub_messages, sub_tools = sagent.llm.sub.calls[0]
    assert sub_messages[0]["content"].startswith("你是一个子代理")
    assert all("帮我整理周报" not in (m.get("content") or "") for m in sub_messages)
    assert len(sub_messages) == 3
    # leaf run: no delegate/create_job in the subagent's tool set (§8.4)
    names = {t.name for t in sub_tools}
    assert "delegate" not in names and "create_job" not in names and "get_current_time" in names

    # the subagent's task/reply must not pollute the main session history (§2.3):
    # exact-match — the delivery run's own text legitimately mentions the summary
    hist = await db.fetchall(sagent.conn,
                             "SELECT content_json FROM session_messages WHERE session_id=?", (SID,))
    msgs = [json.loads(r["content_json"]) for r in hist]
    assert "整理周报" not in msgs and "周报已整理：3 项进展" not in msgs


async def test_subagent_run_restores_tenant_from_job_row(sagent, monkeypatch):
    """docs/14 T1: detached subagent runs carry no context; agent_user_id and
    tenant_id are both restored from the jobs row, so the subagent's panel
    calls keep the parent's tenant instead of falling back to default."""
    import agent_core.run.queue as q
    seen: dict = {}
    real = q.run_tools_loop

    async def spy(agent_, session_id, run_id, text, context, **kw):
        if kw.get("subagent") is not None:  # the delivery run also calls the loop
            seen.update(kw)
        return await real(agent_, session_id, run_id, text, context, **kw)

    monkeypatch.setattr(q, "run_tools_loop", spy)
    now = clock.now()
    async with db.tx(sagent.conn):
        await db.run(sagent.conn, "INSERT OR IGNORE INTO sessions(session_id,summary,created_at,updated_at) "
                                 "VALUES(?, 't', ?, ?)", SID, now, now)
        origin = new_id("run")
        await db.run(sagent.conn, "INSERT INTO runs(run_id,session_id,status,input_text,context_json) "
                                 "VALUES(?,?,'succeeded','seed',?)", origin, SID, json.dumps(CTX))
        job_id = new_id("job")
        await db.run(sagent.conn,
                     "INSERT INTO jobs(job_id,kind,session_id,origin_run_id,status,args_json,"
                     "out_job_id,created_at,updated_at,tenant_id,agent_user_id) "
                     "VALUES(?,'subagent',?,?,'running','{}',NULL,?,?,'t_acme','u_sub1')",
                     job_id, SID, origin, now, now)
    # outside the tx: the detached run takes db.tx on the same connection
    await sagent.runs.enqueue_detached(SID, origin_job_id=job_id, text="任务", profile="worker")
    await sagent.runs.drain()
    assert seen.get("tenant_id") == "t_acme"
    assert seen.get("agent_user_id") == "u_sub1"


async def test_subagent_detached_run_does_not_occupy_session_slot(sagent):
    """While a subagent runs detached, the session still accepts new messages (§8.4)."""
    gate = asyncio.Event()

    async def blocking_sub(messages, tools):
        await gate.wait()
        return text("子任务完成")

    sagent.llm.parent.script = [
        call("create_job", kind="subagent", args={"task": "慢任务"}),
        text("已提交"),
    ]
    sagent.llm.sub.script = [blocking_sub, text("不该被用到")]
    run_id = await submit(sagent, "提交慢任务", "k1", context=CTX)
    await wait_status(sagent, run_id, ("succeeded", "failed"))

    detached = [r for r in await all_runs(sagent) if r["origin_job_id"]][0]
    await wait_status(sagent, detached["run_id"], ("running",))
    # session queue is empty: the detached run holds no slot
    s = sagent.runs._s(SID)
    assert s.queue == []
    queued = await db.fetchone(sagent.conn,
                               "SELECT COUNT(*) AS c FROM runs WHERE session_id=? AND status='queued'", (SID,))
    assert queued["c"] == 0

    # a new user message is accepted and completes while the subagent is still blocked
    run_id2 = await submit(sagent, "再问一句", "k2")
    await wait_status(sagent, run_id2, ("succeeded", "failed"))
    gate.set()
    await sagent.runs.drain()
    assert (await run_row(sagent, run_id2))["status"] == "succeeded"


async def test_subagent_budget_overflows_to_queue_not_reject(sagent, settings):
    """Budget=1: second submission waits as 'submitted', promoted on completion (§8.4)."""
    settings.max_concurrent_subagent_jobs = 1
    gate = asyncio.Event()

    async def blocking_sub(messages, tools):
        await gate.wait()
        return text("A 完成")

    sagent.llm.parent.script = [
        call("create_job", kind="subagent", args={"task": "任务A"}, call_id="j1"),
        call("create_job", kind="subagent", args={"task": "任务B"}, call_id="j2"),
        text("两个都提交了"),
    ]
    sagent.llm.sub.script = [blocking_sub, text("B 完成")]
    run_id = await submit(sagent, "两个任务", "k1", context=CTX)
    await wait_status(sagent, run_id, ("succeeded", "failed"))

    jobs = {r["args_json"]: dict(r) for r in
            await db.fetchall(sagent.conn, "SELECT * FROM jobs ORDER BY rowid")}
    by_task = {json.loads(k)["task"]: v for k, v in jobs.items()}
    assert by_task["任务A"]["status"] == "running"   # detached run started
    assert by_task["任务B"]["status"] == "submitted"  # over budget: waits, never rejected

    gate.set()
    await sagent.runs.drain()
    jobs = [dict(r) for r in await db.fetchall(sagent.conn, "SELECT * FROM jobs ORDER BY rowid")]
    assert [j["status"] for j in jobs] == ["succeeded", "succeeded"]  # B promoted after A finished


async def test_subagent_failure_delivers_failure(sagent):
    sagent.llm.parent.script = [
        call("create_job", kind="subagent", args={"task": "会失败的任务"}),
        text("已提交"),
    ]

    def raiser(messages, tools):
        raise RuntimeError("boom")

    sagent.llm.sub.script = [raiser]
    run_id = await submit(sagent, "提交任务", "k1", context=CTX)
    await wait_status(sagent, run_id, ("succeeded", "failed"))
    await sagent.runs.drain()

    job = await db.fetchone(sagent.conn, "SELECT * FROM jobs")
    assert job["status"] == "failed" and job["error"] == "error:RuntimeError"
    delivery = [r for r in await all_runs(sagent) if r["origin_job_id"] and r["run_id"] != run_id]
    # failure notice is delivered through the same re-entry channel (§6)
    delivered = [r for r in delivery if "已失败" in (r["input_text"] or "")]
    assert delivered and delivered[0]["status"] == "succeeded"


async def test_subagent_dispatch_failure_fails_job_and_delivers(sagent, monkeypatch):
    """enqueue_detached blowing up after the job was promoted to 'running' must
    not orphan it: fail it as dispatch_failed and deliver like any terminal
    transition (restart recovery would otherwise be the only way out)."""
    # first message creates the session row (§6.3: delivery needs a live session)
    sagent.llm.parent.script = [text("好的")]
    first = await submit(sagent, "你好", "k0", context=CTX)
    await wait_status(sagent, first, ("succeeded", "failed"))

    async def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(sagent.runs, "enqueue_detached", boom)
    sagent.llm.parent.script = [
        call("create_job", kind="subagent", args={"task": "分发不了的任务"}),
        text("已提交"),
    ]
    run_id = await submit(sagent, "提交任务", "k1", context=CTX)
    await wait_status(sagent, run_id, ("succeeded", "failed"))
    await sagent.runs.drain()

    job = await db.fetchone(sagent.conn, "SELECT * FROM jobs")
    assert job["status"] == "failed" and job["error"] == "dispatch_failed"
    delivery = [r for r in await all_runs(sagent) if r["origin_job_id"] and r["run_id"] != run_id]
    delivered = [r for r in delivery if "已失败" in (r["input_text"] or "")]
    assert delivered and delivered[0]["status"] == "succeeded"


# --- delegate tool (synchronous) --------------------------------------------------------

async def test_delegate_sequential_results_and_usage_merge(sagent):
    sagent.llm.parent.script = [
        call("delegate", task="查一下 A", call_id="d1"),
        call("delegate", task="查一下 B", call_id="d2"),
        text("都查完了"),
    ]
    sagent.llm.sub.script = [text("结果A"), text("结果B")]
    run_id = await submit(sagent, "查两件事", "k1", context=CTX)
    await sagent.runs.drain()

    row = await run_row(sagent, run_id)
    assert row["status"] == "succeeded"
    # two tool results, in call order (§9.3)
    tool_msgs = [m for m in sagent.llm.parent.calls[-1][0] if m["role"] == "tool"]
    assert "结果A" in tool_msgs[0]["content"] and "结果B" in tool_msgs[1]["content"]
    # subagent usage merged into the parent's terminal event (§2.3)
    _, payload = next(e for e in await events_of(sagent, run_id) if e[0] == "run.succeeded")
    usage = payload["usage"]
    assert usage["llm_calls"] == 5  # parent 3 + sub 2
    assert usage["tool_calls"] == 2
    # the delegate spec exposes the profile enum
    spec = next(t for t in sagent.llm.parent.calls[0][1] if t.name == "delegate")
    assert spec.parameters["properties"]["profile"]["enum"] == ["worker"]


async def test_delegates_in_one_batch_run_concurrently(sagent):
    """Two delegate calls in ONE assistant message overlap (§2.2): each sub
    blocks until both have started; sequential execution would deadlock the
    first sub into the wait_for timeout and fail the assertion."""
    gate = asyncio.Event()
    started = 0

    async def sub_handler(messages, tools):
        nonlocal started
        started += 1
        if started == 2:
            gate.set()
        await asyncio.wait_for(gate.wait(), timeout=5)
        return text("ok")

    sagent.llm.parent.script = [
        LLMResponse(tool_calls=[
            ToolCall(id="d1", name="delegate", arguments={"task": "查 A"}),
            ToolCall(id="d2", name="delegate", arguments={"task": "查 B"}),
        ]),
        text("两个都完成了"),
    ]
    sagent.llm.sub.script = [sub_handler, sub_handler]
    run_id = await submit(sagent, "并发查两件事", "k1", context=CTX)
    await sagent.runs.drain()

    row = await run_row(sagent, run_id)
    assert row["status"] == "succeeded" and row["error"] is None
    tool_msgs = [m for m in sagent.llm.parent.calls[-1][0] if m["role"] == "tool"]
    assert len(tool_msgs) == 2
    assert all('"ok"' in m["content"] or "ok" in m["content"] for m in tool_msgs)


async def test_mixed_batch_results_keep_call_order(sagent):
    """Mixed batch: delegate runs concurrently, other tools sequentially,
    tool results still appended in the original tool_call order (§2.2)."""
    sagent.llm.parent.script = [
        LLMResponse(tool_calls=[
            ToolCall(id="d1", name="delegate", arguments={"task": "查 A"}),
            ToolCall(id="t1", name="get_current_time", arguments={}),
        ]),
        text("完成"),
    ]
    sagent.llm.sub.script = [text("结果A")]
    run_id = await submit(sagent, "混合批次", "k1", context=CTX)
    await sagent.runs.drain()

    row = await run_row(sagent, run_id)
    assert row["status"] == "succeeded" and row["error"] is None
    tool_msgs = [m for m in sagent.llm.parent.calls[-1][0] if m["role"] == "tool"]
    assert len(tool_msgs) == 2
    assert "结果A" in tool_msgs[0]["content"]  # d1 first, despite being a task
    assert "tool.get_current_time" in tool_msgs[1]["content"]


async def test_delegate_failure_isolated(sagent):
    """A failing subagent is a tool error the parent self-corrects from (§11)."""
    def raiser(messages, tools):
        raise RuntimeError("boom")

    sagent.llm.parent.script = [
        call("delegate", task="会失败的子任务", call_id="d1"),
        text("子任务失败了，我直接回答"),
    ]
    sagent.llm.sub.script = [raiser]
    run_id = await submit(sagent, "委派任务", "k1", context=CTX)
    await sagent.runs.drain()

    row = await run_row(sagent, run_id)
    assert row["status"] == "succeeded" and row["error"] is None
    tool_msgs = [m for m in sagent.llm.parent.calls[-1][0] if m["role"] == "tool"]
    assert "子代理执行失败" in tool_msgs[0]["content"]
    jobs = await db.fetchone(sagent.conn, "SELECT COUNT(*) AS c FROM jobs")
    assert jobs["c"] == 0  # delegate never touches the jobs table


async def test_subagent_invalid_args_is_tool_error(sagent):
    sagent.llm.parent.script = [
        call("create_job", kind="subagent", args={}),  # task missing
        text("参数不对，我换个写法"),
    ]
    run_id = await submit(sagent, "提交任务", "k1", context=CTX)
    await sagent.runs.drain()
    row = await run_row(sagent, run_id)
    assert row["status"] == "succeeded"
    tool_msgs = [m for m in sagent.llm.parent.calls[-1][0] if m["role"] == "tool"]
    assert "参数不符合要求" in tool_msgs[0]["content"]


# --- restart recovery (§8.4, §11) ---------------------------------------------------------

async def test_restart_fails_orphan_subagent_jobs(sagent, settings):
    """Subagent jobs/runs left by a dead process fail as 'interrupted' with
    delivery; external jobs are untouched (polling resumes, §8.1)."""
    now = clock.now()
    async with db.tx(sagent.conn):
        await db.run(sagent.conn, "INSERT OR IGNORE INTO sessions(session_id,summary,created_at,updated_at) "
                                 "VALUES(?, 't', ?, ?)", SID, now, now)
        await db.run(sagent.conn, "INSERT INTO runs(run_id,session_id,status,input_text,context_json) "
                                 "VALUES(?,?,'succeeded','seed',?)", new_id("run"), SID, json.dumps(CTX))
        origin = await db.fetchone(sagent.conn, "SELECT run_id FROM runs ORDER BY rowid LIMIT 1")
        # orphaned builtin job: detached run left 'running' by the dead process
        job_a, run_a = new_id("job"), new_id("run")
        await db.run(sagent.conn, "INSERT INTO jobs(job_id,kind,session_id,origin_run_id,status,"
                                 "args_json,out_job_id,created_at,updated_at) "
                                 "VALUES(?,'subagent',?,?,'running','{}',NULL,?,?)",
                     job_a, SID, origin["run_id"], now, now)
        await db.run(sagent.conn, "INSERT INTO runs(run_id,session_id,status,input_text,origin_job_id) "
                                 "VALUES(?,?,'running','任务A',?)", run_a, SID, job_a)
        # over-budget job left 'submitted' with a queued run
        job_b, run_b = new_id("job"), new_id("run")
        await db.run(sagent.conn, "INSERT INTO jobs(job_id,kind,session_id,origin_run_id,status,"
                                 "args_json,out_job_id,created_at,updated_at) "
                                 "VALUES(?,'subagent',?,?,'submitted','{}',NULL,?,?)",
                     job_b, SID, origin["run_id"], now, now)
        await db.run(sagent.conn, "INSERT INTO runs(run_id,session_id,status,input_text,origin_job_id) "
                                 "VALUES(?,?,'queued','任务B',?)", run_b, SID, job_b)
        # external job: must survive recovery untouched
        job_x = new_id("job")
        await db.run(sagent.conn, "INSERT INTO jobs(job_id,kind,session_id,origin_run_id,status,"
                                 "args_json,out_job_id,created_at,updated_at) "
                                 "VALUES(?,'media',?,?,'running','{}','oj_x',?,?)",
                     job_x, SID, origin["run_id"], now, now)

    from agent_core.core import Agent
    a2 = await Agent.create(settings, llm=MockLLM())  # same db file; job plane disabled
    await a2.start()
    try:
        assert (await job_row(a2, job_a))["status"] == "failed"
        assert (await job_row(a2, job_a))["error"] == "interrupted"
        assert (await job_row(a2, job_b))["status"] == "failed"  # submitted: also terminal
        assert (await run_row(a2, run_a))["status"] == "interrupted"
        assert (await run_row(a2, run_b))["status"] == "interrupted"  # not re-queued (§8.4)
        assert (await job_row(a2, job_x))["status"] == "running"     # external: pull-only resume
        # both orphans deliver their failure notice (workers may have already
        # claimed them: recover_queued starts right after recover(), so no
        # status filter here)
        deliveries = [dict(r) for r in await db.fetchall(
            a2.conn, "SELECT * FROM runs WHERE origin_job_id IN (?,?)", (job_a, job_b))]
        assert len([r for r in deliveries if "已失败" in (r["input_text"] or "")]) == 2
    finally:
        await a2.runs.drain()
        await a2.stop()