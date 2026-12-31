"""Job mechanism tests (docs/12 §6-§9, agent side).

The panel job router is stubbed in-process (StubJobsClient): these tests cover
discovery degradation, create_job submission (including auth propagation), the
JobManager poll state machine (idempotent completion, error budget, poll
timeout, terminal-without-delivery on auth loss) and the re-entry channel
(queue_max bypass, flood cap, gone session).
"""

import json

import pytest
from common import clock

from agent_core import db
from agent_core.jobs.client import JobError
from agent_core.llm.mock import MockLLM, call, text
from agent_core.mcp.host import MCPAuthorizationLost, MCPAuthorizationRequired
from agent_core.run import queue as run_queue
from common.ids import new_id
from common.models import AgentMessageIn

pytestmark = pytest.mark.anyio

SID = "s_jobs"


class StubJobsClient:
    """In-process stand-in for the panel job router (docs/12 §7.1 layer one)."""

    def __init__(self):
        self.kinds_list = [{"kind": "media", "description": "生成图片",
                            "args_schema": {"type": "object", "properties": {"prompt": {"type": "string"}}}}]
        self.kinds_error: Exception | None = None
        self.submit_error: Exception | None = None
        self.submits: list[tuple] = []
        self.status_calls: list[tuple] = []
        self.statuses: dict[str, object] = {}  # out_job_id -> response dict | Exception

    def __call__(self):  # the fixture assigns the stub as jobs.client; calling it
        return self      # must yield the client itself (docs/14 T3 client() seam)

    async def kinds(self, session_id, run_id, agent_user_id=None, tenant_id=None):
        if self.kinds_error:
            raise self.kinds_error
        return self.kinds_list

    async def submit(self, session_id, run_id, kind, args, job_id, agent_user_id=None, tenant_id=None):
        self.submits.append((session_id, run_id, kind, args, job_id))
        if self.submit_error:
            raise self.submit_error
        return {"out_job_id": "oj_x"}

    async def status(self, session_id, run_id, kind, out_job_id, agent_user_id=None,
                     tenant_id=None):
        self.status_calls.append((session_id, run_id, kind, out_job_id))
        item = self.statuses.get(out_job_id, {"status": "running"})
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
async def jagent(settings):
    # The job plane points at a URL so discovery/submit/poll have a client;
    # the client itself is stubbed in-process (no HTTP).
    settings.job_url = "http://hub.test/jobs"
    settings.job_token = "t"
    from agent_core.core import Agent
    a = await Agent.create(settings, llm=MockLLM())
    stub = StubJobsClient()
    a.jobs.client = stub  # callable stub: doubles as the client() seam and the
                          # assertion handle for the tests below
    yield a
    await a.stop()


def msg(text_, key, context=None, tenant_id=None):
    kwargs = {"tenant_id": tenant_id} if tenant_id else {}
    return AgentMessageIn(text=text_, idempotency_key=key, context=context, **kwargs)


async def submit_msg(agent, text_, key="k1", context=None, tenant_id=None):
    status, body = await agent.runs.submit(
        SID, msg(text_, key, context=context, tenant_id=tenant_id))
    assert status == 202
    await agent.runs.drain()
    return body["run_id"]


async def run_row(agent, run_id):
    return await db.fetchone(agent.conn, "SELECT * FROM runs WHERE run_id=?", (run_id,))


async def job_row(agent, job_id):
    return await db.fetchone(agent.conn, "SELECT * FROM jobs WHERE job_id=?", (job_id,))


async def events_of(agent, run_id):
    rows = await db.fetchall(agent.conn,
                             "SELECT type, payload_json FROM run_events WHERE run_id=? ORDER BY seq", (run_id,))
    return [(r["type"], json.loads(r["payload_json"])) for r in rows]


async def seed_running_job(agent, *, out_job_id="oj_x", age=0.0, errors=0):
    """A running external job plus its (already finished) origin run/session."""
    now = clock.now() - age
    job_id, origin_run = new_id("job"), new_id("run")
    async with db.tx(agent.conn):
        await db.run(agent.conn, "INSERT OR IGNORE INTO sessions(session_id,summary,created_at,updated_at) "
                                 "VALUES(?, 't', ?, ?)", SID, now, now)
        await db.run(agent.conn, "INSERT INTO runs(run_id,session_id,status,input_text,context_json) "
                                 "VALUES(?,?,'succeeded','seed',?)",
                     origin_run, SID, json.dumps({"conversation_id": "c1"}))
        await db.run(agent.conn,
                     "INSERT INTO jobs(job_id,kind,tenant_id,session_id,origin_run_id,status,"
                     "args_json,out_job_id,consecutive_errors,created_at,updated_at) "
                     "VALUES(?,'media','acme',?,?,'running','{}',?,?,?,?)",
                     job_id, SID, origin_run, out_job_id, errors, now, now)
    return job_id, origin_run


# --- discovery ----------------------------------------------------------------------

async def test_discovery_unavailable_degrades(jagent):
    """Panel unreachable => external kinds drop, builtin subagent stays (§7.3, §9.4)."""
    jagent.jobs.client.kinds_error = JobError(0, "unavailable")
    seen = {}

    def first(messages, tools):
        seen["names"] = [t.name for t in tools]
        spec = next(t for t in tools if t.name == "create_job")
        seen["enum"] = spec.parameters["properties"]["kind"]["enum"]
        return text("好的")

    jagent.llm = MockLLM(script=[first])
    run_id = await submit_msg(jagent, "你好")
    row = await run_row(jagent, run_id)
    assert row["status"] == "succeeded" and row["error"] is None
    assert "create_job" in seen["names"] and seen["enum"] == ["subagent"]


async def test_discovery_auth_lost_fails_run(jagent):
    """Auth failure during discovery propagates like the MCP tool plane's (§7.5)."""
    jagent.jobs.client.kinds_error = MCPAuthorizationLost("jobs_kinds")
    jagent.llm = MockLLM(script=[text("不应被调用")])
    run_id = await submit_msg(jagent, "你好")
    row = await run_row(jagent, run_id)
    assert row["status"] == "failed" and row["error"] == "authorization_lost"
    evs = [t for t, _ in await events_of(jagent, run_id)]
    assert "run.authorization_lost" in evs and "run.started" not in evs


# --- create_job tool ------------------------------------------------------------------

async def test_create_job_happy_path(jagent):
    def first(messages, tools):
        spec = next(t for t in tools if t.name == "create_job")
        # dynamic enum = discovered kinds (bare names, docs/14 T3) +
        # builtin subagent (§7.3, §9.4)
        assert spec.parameters["properties"]["kind"]["enum"] == ["media", "subagent"]
        return call("create_job", kind="media", args={"prompt": "画一只猫"})

    jagent.llm = MockLLM(script=[first, text("已提交，完成后通知你")])
    run_id = await submit_msg(jagent, "帮我生成一张图",
                              context={"conversation_id": "c1"}, tenant_id="acme")
    row = await run_row(jagent, run_id)
    assert row["status"] == "succeeded"

    stub = jagent.jobs.client
    # the submit carries the bare kind plus the pre-generated local job_id,
    # which the panel echoes back on status/callback (§7.4)
    assert len(stub.submits) == 1
    s_sid, s_run, s_kind, s_args, s_job_id = stub.submits[0]
    assert (s_sid, s_run, s_kind, s_args) == (SID, run_id, "media", {"prompt": "画一只猫"})
    jobs = await db.fetchall(jagent.conn, "SELECT * FROM jobs")
    assert len(jobs) == 1
    j = jobs[0]
    assert j["kind"] == "media" and j["tenant_id"] == "acme" and j["status"] == "running"
    assert j["job_id"] == s_job_id  # the row carries the id handed to the panel
    assert j["out_job_id"] == "oj_x" and j["origin_run_id"] == run_id and j["session_id"] == SID
    assert json.loads(j["args_json"]) == {"prompt": "画一只猫"}
    # the model saw the job_id in the tool result and replied accordingly
    tool_msg = [m for m in jagent.llm.calls[-1][0] if m["role"] == "tool"][-1]
    assert j["job_id"] in tool_msg["content"]


async def test_create_job_duplicate_out_job_id_is_tool_error(jagent):
    """The unique (tenant_id, kind, out_job_id) index (§8.2, docs/14) rejects
    a handle the tenant's panel already handed out: a clean tool error the
    model can see, never a crashed run (the orphaned external job is logged
    for ops)."""
    await seed_running_job(jagent, out_job_id="oj_x")  # stub always returns oj_x
    def first(messages, tools):
        return call("create_job", kind="media", args={"prompt": "再画一只"})

    jagent.llm = MockLLM(script=[first, text("提交失败了")])
    # same tenant as the seeded row, so the unique index actually rejects it
    run_id = await submit_msg(jagent, "帮我生成",
                              context={"conversation_id": "c1"}, tenant_id="acme")
    row = await run_row(jagent, run_id)
    assert row["status"] == "succeeded"  # run survives; the model self-corrects
    jobs = await db.fetchall(jagent.conn, "SELECT * FROM jobs")
    assert len(jobs) == 1  # only the seeded job; the conflicting INSERT rolled back
    tool_msg = [m for m in jagent.llm.calls[-1][0] if m["role"] == "tool"][-1]
    assert "重复的 out_job_id" in tool_msg["content"]


async def test_create_job_unknown_kind_is_tool_error(jagent):
    """Kind retired between discovery and call => model-visible error, run continues (§7.3)."""
    def first(messages, tools):
        return call("create_job", kind="nope", args={})

    jagent.llm = MockLLM(script=[first, text("该类型暂不可用")])
    run_id = await submit_msg(jagent, "试试")
    row = await run_row(jagent, run_id)
    assert row["status"] == "succeeded"
    assert not jagent.jobs.client.submits
    tool_msg = [m for m in jagent.llm.calls[-1][0] if m["role"] == "tool"][-1]
    assert "未知或无权限的 kind" in tool_msg["content"]


async def test_create_job_auth_lost_fails_run(jagent):
    jagent.jobs.client.submit_error = MCPAuthorizationLost("job_submit")
    jagent.llm = MockLLM(script=[lambda m, t: call("create_job", kind="media", args={})])
    run_id = await submit_msg(jagent, "生成")
    row = await run_row(jagent, run_id)
    assert row["status"] == "failed" and row["error"] == "authorization_lost"
    evs = dict(await events_of(jagent, run_id))
    assert evs["run.authorization_lost"]["stage"] == "job_submit"


async def test_create_job_auth_required_fails_run(jagent):
    jagent.jobs.client.submit_error = MCPAuthorizationRequired(
        "job_submit", {"system": "oa", "bind_url": "http://hub.test/bind"})
    jagent.llm = MockLLM(script=[lambda m, t: call("create_job", kind="media", args={})])
    run_id = await submit_msg(jagent, "生成")
    row = await run_row(jagent, run_id)
    assert row["status"] == "failed" and row["error"] == "authorization_required"
    evs = dict(await events_of(jagent, run_id))
    assert evs["run.authorization_required"]["panel_data"]["system"] == "oa"


# --- JobManager poll state machine ------------------------------------------------------

async def test_poll_succeeded_delivers(jagent):
    job_id, _ = await seed_running_job(jagent)
    # a matching echoed correlation id passes verification (§7.4)
    jagent.jobs.client.statuses["oj_x"] = {"status": "succeeded", "result": {"url": "http://img/1.png"},
                                           "job_id": job_id}
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "succeeded" and j["completed_at"] is not None
    assert json.loads(j["result_json"]) == {"url": "http://img/1.png"}

    await jagent.runs.drain()
    deliveries = await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id=?", (job_id,))
    assert len(deliveries) == 1
    d = deliveries[0]
    assert d["status"] == "succeeded" and d["session_id"] == SID
    assert d["idempotency_key"] == f"job-{job_id}-done"
    # delivery text carries kind, job id and result (§6.4); context reused from origin (§6)
    assert "media" in d["input_text"] and job_id in d["input_text"] and "http://img/1.png" in d["input_text"]
    assert json.loads(d["context_json"]) == {"conversation_id": "c1"}
    evs = dict(await events_of(jagent, d["run_id"]))
    assert evs["message.completed"]["context"] == {"conversation_id": "c1"}


async def test_poll_completion_is_idempotent(jagent):
    """Only the running -> terminal transition enqueues (§6.2 rowcount gate)."""
    job_id, _ = await seed_running_job(jagent)
    stale = dict(await job_row(jagent, job_id))  # snapshot while still running
    jagent.jobs.client.statuses["oj_x"] = {"status": "succeeded", "result": {"a": 1}}
    await jagent.jobs.poll_pass()
    await jagent.jobs._succeed(stale, {"a": 2})  # stale snapshot: rowcount 0, no second delivery
    await jagent.runs.drain()
    deliveries = await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id=?", (job_id,))
    assert len(deliveries) == 1
    assert json.loads((await job_row(jagent, job_id))["result_json"]) == {"a": 1}  # first result wins


async def test_poll_failed_delivers(jagent):
    job_id, _ = await seed_running_job(jagent)
    jagent.jobs.client.statuses["oj_x"] = {"status": "failed", "error": "生成超时"}
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "failed" and j["error"] == "生成超时"
    await jagent.runs.drain()
    deliveries = await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id=?", (job_id,))
    assert len(deliveries) == 1
    assert "已失败" in deliveries[0]["input_text"] and "生成超时" in deliveries[0]["input_text"]


async def test_poll_running_is_noop(jagent):
    job_id, _ = await seed_running_job(jagent)
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "running" and j["consecutive_errors"] == 0
    assert not await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id IS NOT NULL")


async def test_poll_echo_mismatch_is_refused(jagent):
    """A status response echoing a different correlation id than the one we
    submitted would write one job's result onto another — refuse and burn the
    error budget instead of applying it (§7.4)."""
    job_id, _ = await seed_running_job(jagent)
    jagent.jobs.client.statuses["oj_x"] = {"status": "succeeded",
                                           "result": {"url": "http://img/wrong.png"},
                                           "job_id": "job_someone_else"}
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "running" and j["consecutive_errors"] == 1
    assert j["result_json"] is None
    await jagent.runs.drain()
    assert not await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id IS NOT NULL")


async def test_poll_error_budget_and_reset(jagent):
    """Transport/5xx errors burn budget, not the job; a success resets it (§8.1)."""
    job_id, _ = await seed_running_job(jagent)
    jagent.jobs.client.statuses["oj_x"] = JobError(500, "boom")
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "running" and j["consecutive_errors"] == 1
    jagent.jobs.client.statuses["oj_x"] = {"status": "running"}
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "running" and j["consecutive_errors"] == 0


async def test_poll_error_budget_exhausted_fails_and_delivers(jagent):
    job_id, _ = await seed_running_job(jagent, errors=jagent.s.job_max_consecutive_errors - 1)
    jagent.jobs.client.statuses["oj_x"] = JobError(0, "unavailable")
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "failed" and j["error"] == "poll_errors"
    await jagent.runs.drain()
    deliveries = await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id=?", (job_id,))
    assert len(deliveries) == 1 and "已失败" in deliveries[0]["input_text"]


async def test_poll_timeout_fails_without_polling(jagent):
    job_id, _ = await seed_running_job(jagent, age=jagent.s.job_max_poll_duration + 1)
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "failed" and j["error"] == "poll_timeout"
    assert jagent.jobs.client.status_calls == []  # budget check precedes any poll
    await jagent.runs.drain()
    deliveries = await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id=?", (job_id,))
    assert len(deliveries) == 1


async def test_poll_auth_lost_is_terminal_without_delivery(jagent):
    """§6.3: user lost authorization — the job fails, nothing is delivered."""
    job_id, _ = await seed_running_job(jagent)
    jagent.jobs.client.statuses["oj_x"] = MCPAuthorizationLost("job_poll")
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "failed" and j["error"] == "authorization"
    await jagent.runs.drain()
    assert not await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id IS NOT NULL")


# --- re-entry channel (§6) ----------------------------------------------------------------

async def test_delivery_bypasses_queue_max(jagent):
    """queue_max full of user runs must not wedge a job delivery (§6.3)."""
    now = clock.now()
    async with db.tx(jagent.conn):
        await db.run(jagent.conn, "INSERT OR IGNORE INTO sessions(session_id,summary,created_at,updated_at) "
                                  "VALUES(?, 't', ?, ?)", SID, now, now)
        for i in range(jagent.s.queue_max):
            await db.run(jagent.conn, "INSERT INTO runs(run_id,session_id,status,input_text,idempotency_key) "
                                      "VALUES(?,?,'queued','x',?)", new_id("run"), SID, new_id("key"))
    job_id, _ = await seed_running_job(jagent)
    jagent.jobs.client.statuses["oj_x"] = {"status": "succeeded", "result": None}
    await jagent.jobs.poll_pass()
    deliveries = await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id=?", (job_id,))
    assert len(deliveries) == 1  # enqueued despite queue_max being full
    await jagent.runs.drain()


async def test_delivery_respects_flood_cap(jagent, monkeypatch):
    monkeypatch.setattr(run_queue, "JOB_ENQUEUE_CAP", 2)
    job_id, _ = await seed_running_job(jagent)
    now = clock.now()
    async with db.tx(jagent.conn):
        for _ in range(2):  # already at the cap
            await db.run(jagent.conn, "INSERT INTO runs(run_id,session_id,status,input_text,idempotency_key) "
                                      "VALUES(?,?,'queued','x',?)", new_id("run"), SID, new_id("key"))
    jagent.jobs.client.statuses["oj_x"] = {"status": "succeeded", "result": None}
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "succeeded"  # job stays terminal...
    assert not await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id=?", (job_id,))
    # ...but no delivery run is created under the flood cap


async def test_delivery_dropped_when_session_gone(jagent):
    """§6.3: session deleted — the job completes, the delivery is dropped."""
    job_id, _ = await seed_running_job(jagent)
    await db.run(jagent.conn, "DELETE FROM sessions WHERE session_id=?", (SID,))
    jagent.jobs.client.statuses["oj_x"] = {"status": "succeeded", "result": {"a": 1}}
    await jagent.jobs.poll_pass()
    j = await job_row(jagent, job_id)
    assert j["status"] == "succeeded"
    assert not await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE origin_job_id=?", (job_id,))


async def test_delivery_idempotent_on_replay(jagent):
    """Same idempotency_key twice => one run (replay path of the channel)."""
    await seed_running_job(jagent)
    ok1 = await jagent.runs.enqueue_job_completion(
        SID, "job media done", {"conversation_id": "c1"},
        idempotency_key="job-oj_x-done", origin_job_id="oj_x")
    ok2 = await jagent.runs.enqueue_job_completion(
        SID, "job media done", {"conversation_id": "c1"},
        idempotency_key="job-oj_x-done", origin_job_id="oj_x")
    assert ok1 and ok2
    rows = await db.fetchall(jagent.conn, "SELECT * FROM runs WHERE idempotency_key='job-oj_x-done'")
    assert len(rows) == 1