"""End-to-end job flow (docs/12 §6, §7, §10.1).

A real agent_core talks to the real panel job router over an ASGI transport,
which forwards to the real mock_internal task API. One process, four parts:

    user message → run → discovery + create_job → panel /jobs/submit
    → mock task → poll pass → terminal transition → re-entry delivery run
    → message.completed (delivered to the user by gateway-back, out of scope here).

The agent's emitter stays off (background=False); post-split the panel no
longer receives agent events (docs/13 §5.3), so the delivery assertion stops
at the run event.
"""

import json

import httpx
import pytest

from agent_core import db as agent_db
from agent_core.config import Settings as AgentSettings
from agent_core.core import Agent
from agent_core.llm.mock import MockLLM, call, text
from common.models import AgentMessageIn

pytestmark = pytest.mark.anyio

# the agent-side context shape the panel forwards (inbound.py): SendContext-
# compatible, no "scope" (that is gateway-side only)
CTX = {"conversation_id": "c_zhangsan", "reply_to": "m_seed_1", "channel_metadata": {}}


@pytest.fixture
async def e2e(env, tmp_path):
    await env.bind("zhangsan")
    agent_uid = env.users["zhangsan"]
    session_id = f"sess_{agent_uid}"  # opaque to agent_core; back owns sessions now

    agent_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=env.client.app),
                                   base_url="http://hub")
    # job plane: one server ("hub") whose URL routes over the ASGI transport to
    # the real panel job router; the token is the panel's k_agent_jobs so the
    # router accepts the agent's Bearer auth.
    jobs_cfg = tmp_path / "jobs_servers.json"
    jobs_cfg.write_text(json.dumps({"servers": [
        {"name": "hub", "url": "http://hub/jobs", "token": env.hub.s.k_agent_jobs}]}),
        encoding="utf-8")
    s = AgentSettings(db_path=str(tmp_path / "agent_e2e.db"), background=False,
                      mcp_servers_config="", jobs_servers_config=str(jobs_cfg))
    a = await Agent.create(s, llm=MockLLM(), http=agent_http)
    await a.start()  # background=False keeps the poll loop manual (poll_pass is explicit)
    yield a, session_id, agent_uid, env
    await a.stop()
    await agent_http.aclose()


async def test_e2e_job_full_cycle(e2e, advance):
    a, session_id, agent_uid, env = e2e
    # 1) the model discovers "media" and submits a job with a short simulated duration
    def first(messages, tools):
        spec = next(t for t in tools if t.name == "create_job")
        assert spec.parameters["properties"]["kind"]["enum"] == ["job__hub__media", "subagent"]
        return call("create_job", kind="job__hub__media",
                    args={"prompt": "画一只猫", "simulate_seconds": 5})

    a.llm.script = [first, text("已提交，完成后通知你"), text("图片生成好了")]
    status, body = await a.runs.submit(session_id, AgentMessageIn(
        text="帮我生成一张猫的图片", idempotency_key="k1", context=CTX, agent_user_id=agent_uid))
    assert status == 202
    await a.runs.drain()

    run = await agent_db.fetchone(a.conn, "SELECT * FROM runs WHERE run_id=?", (body["run_id"],))
    assert run["status"] == "succeeded", (run["status"], run["error"])

    # 2) the job is persisted with the panel handle and stays running until due
    jobs = await agent_db.fetchall(a.conn, "SELECT * FROM jobs")
    assert len(jobs) == 1
    job = jobs[0]
    assert job["kind"] == "media" and job["server"] == "hub" and job["status"] == "running"
    assert job["out_job_id"].startswith("task_")
    assert job["session_id"] == session_id and job["origin_run_id"] == run["run_id"]
    assert json.loads(job["args_json"]) == {"prompt": "画一只猫", "simulate_seconds": 5}

    await a.jobs.poll_pass()  # not due yet: the mock reports running
    again = await agent_db.fetchone(a.conn, "SELECT status FROM jobs WHERE job_id=?", (job["job_id"],))
    assert again["status"] == "running"

    # 3) time passes; the mock settles lazily on the next read, the poll pass
    #    flips the job terminal and the re-entry channel enqueues the delivery
    advance(6)
    await a.jobs.poll_pass()
    job = await agent_db.fetchone(a.conn, "SELECT * FROM jobs WHERE job_id=?", (job["job_id"],))
    assert job["status"] == "succeeded"
    result = json.loads(job["result_json"])
    assert result["url"].startswith("https://mock-media.example/")

    await a.runs.drain()
    deliveries = await agent_db.fetchall(a.conn, "SELECT * FROM runs WHERE origin_job_id=?",
                                         (job["job_id"],))
    assert len(deliveries) == 1
    d = deliveries[0]
    assert d["status"] == "succeeded" and d["session_id"] == session_id
    assert result["url"] in d["input_text"] and job["job_id"] in d["input_text"]
    # origin context reused (§6), plus the agent_user_id the queue stores alongside
    # and the tenant_id injected by the queue (docs/14 T1)
    assert json.loads(d["context_json"]) == {**CTX, "agent_user_id": agent_uid,
                                             "tenant_id": "default"}

    # 4) the delivery run's reply carries the context (gateway-back delivers it)
    evs = await agent_db.fetchall(a.conn, "SELECT type, payload_json FROM run_events "
                                          "WHERE run_id=? ORDER BY seq", (d["run_id"],))
    mc = [json.loads(r["payload_json"]) for r in evs if r["type"] == "message.completed"]
    assert len(mc) == 1 and mc[0]["context"] == {**CTX, "agent_user_id": agent_uid,
                                                 "tenant_id": "default"}


async def test_e2e_failed_task_delivers_failure(e2e, advance):
    """A task that fails at the mock still produces one delivery run (§6.4)."""
    a, session_id, agent_uid, env = e2e
    def first(messages, tools):
        return call("create_job", kind="job__hub__media",
                    args={"prompt": "再来一张", "simulate_seconds": 1, "fail": True})

    a.llm.script = [first, text("已提交"), text("任务失败了")]
    status, body = await a.runs.submit(session_id, AgentMessageIn(
        text="再来一张", idempotency_key="k1", context=CTX, agent_user_id=agent_uid))
    assert status == 202
    await a.runs.drain()

    job = (await agent_db.fetchall(a.conn, "SELECT * FROM jobs"))[0]
    advance(2)
    await a.jobs.poll_pass()
    job = await agent_db.fetchone(a.conn, "SELECT * FROM jobs WHERE job_id=?", (job["job_id"],))
    assert job["status"] == "failed" and job["error"] == "simulated failure"

    await a.runs.drain()
    deliveries = await agent_db.fetchall(a.conn, "SELECT * FROM runs WHERE origin_job_id=?",
                                         (job["job_id"],))
    assert len(deliveries) == 1
    assert "已失败" in deliveries[0]["input_text"] and "simulated failure" in deliveries[0]["input_text"]