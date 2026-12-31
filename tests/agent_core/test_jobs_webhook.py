"""Job webhook tests (docs/12 §7.4, docs/14 T3, agent side).

Covers the single POST /webhook/jobs endpoint: shared-secret validation,
webhook-mode gating, body validation, the (kind, out_job_id) fallback lookup
(ambiguous matches refused), and idempotent terminal transitions through
JobManager.apply_callback (a replayed callback must not double-deliver). Also
the poll-side behavior in webhook mode: the poller must NOT call the panel's
status endpoint, and the timeout safety net reports webhook_timeout.
"""

import json

import httpx
import pytest

from agent_core import db
from agent_core.app import create_app
from agent_core.llm.mock import MockLLM
from common.ids import new_id
from tests.agent_core.test_jobs import StubJobsClient

pytestmark = pytest.mark.anyio

SID = "s_jobs_wh"
SECRET = "s3cret"


@pytest.fixture
async def whagent(settings):
    settings.job_webhook_secret = SECRET
    settings.job_url = "http://hub.test/jobs"  # needed by the poll-side tests below
    from agent_core.core import Agent
    a = await Agent.create(settings, llm=MockLLM())
    a.jobs.client = lambda: StubJobsClient()  # never called in webhook mode
    yield a
    await a.stop()


@pytest.fixture
async def whclient(whagent):
    # ASGITransport (not TestClient): the app shares the test's event loop,
    # so db.tx locks bound by the fixture stay valid across both sides.
    async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(agent=whagent)),
            base_url="http://agent") as c:
        yield c


async def hook(client, body, secret=SECRET):
    headers = {"X-Webhook-Secret": secret} if secret is not None else {}
    return await client.post("/webhook/jobs", json=body, headers=headers)


async def job_row(agent, job_id):
    return await db.fetchone(agent.conn, "SELECT * FROM jobs WHERE job_id=?", (job_id,))


async def deliveries(agent, job_id):
    return await db.fetchall(agent.conn,
                             "SELECT * FROM runs WHERE origin_job_id=?", (job_id,))


async def seed_job(agent, *, out_job_id="oj_w", tenant_id="acme", kind="media", age=0.0):
    """A running external job plus its (already finished) origin run/session,
    mirroring test_jobs.seed_running_job."""
    from common import clock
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
                     "VALUES(?,?,?,?,?,'running','{}',?,?,?,?)",
                     job_id, kind, tenant_id, SID, origin_run, out_job_id, 0, now, now)
    return job_id


# --- happy paths (legacy fallback: no echoed job_id, located by kind + handle) -------

async def test_succeeded_callback_completes_and_delivers(whagent, whclient):
    job_id = await seed_job(whagent)
    r = await hook(whclient, {"kind": "media", "out_job_id": "oj_w", "status": "succeeded",
                        "result": {"url": "https://x/1.bin"}})
    assert r.status_code == 200 and r.json()["job_id"] == job_id
    job = await job_row(whagent, job_id)
    assert job["status"] == "succeeded"
    assert json.loads(job["result_json"]) == {"url": "https://x/1.bin"}
    assert len(await deliveries(whagent, job_id)) == 1  # completion run enqueued


async def test_failed_callback_completes_and_delivers(whagent, whclient):
    job_id = await seed_job(whagent)
    r = await hook(whclient, {"kind": "media", "out_job_id": "oj_w", "status": "failed", "error": "boom"})
    assert r.status_code == 200
    job = await job_row(whagent, job_id)
    assert job["status"] == "failed" and job["error"] == "boom"
    assert len(await deliveries(whagent, job_id)) == 1


async def test_running_callback_is_a_noop(whagent, whclient):
    job_id = await seed_job(whagent)
    r = await hook(whclient, {"kind": "media", "out_job_id": "oj_w", "status": "running"})
    assert r.status_code == 200
    job = await job_row(whagent, job_id)
    assert job["status"] == "running"
    assert len(await deliveries(whagent, job_id)) == 0


async def test_replayed_callback_delivers_once(whagent, whclient):
    """Idempotency anchor: the conditional UPDATE on status='running' makes
    the second (or replayed) callback a no-op — one delivery, ever."""
    job_id = await seed_job(whagent)
    body = {"kind": "media", "out_job_id": "oj_w", "status": "succeeded", "result": {"n": 1}}
    assert (await hook(whclient, body)).status_code == 200
    assert (await hook(whclient, body)).status_code == 200  # replay
    job = await job_row(whagent, job_id)
    assert job["status"] == "succeeded"
    assert len(await deliveries(whagent, job_id)) == 1


# --- correlation path: echoed job_id is the primary lookup key ----------------------

async def test_callback_with_echoed_job_id_completes(whagent, whclient):
    """The correlated path (§7.4): the callback carries agent_core's own job_id
    (handed over at submit); it is located by primary key, not by handle."""
    job_id = await seed_job(whagent)
    r = await hook(whclient, {"job_id": job_id, "kind": "media", "out_job_id": "oj_w",
                              "status": "succeeded", "result": {"n": 1}})
    assert r.status_code == 200 and r.json()["job_id"] == job_id
    job = await job_row(whagent, job_id)
    assert job["status"] == "succeeded"
    assert len(await deliveries(whagent, job_id)) == 1


async def test_echoed_job_id_mismatch_is_rejected(whagent, whclient):
    """job_id resolves to a row, but the claimed kind/out_job_id disagree:
    cross-wired or forged callback — 409, nothing applied."""
    job_id = await seed_job(whagent)
    r = await hook(whclient, {"job_id": job_id, "kind": "media", "out_job_id": "oj_OTHER",
                              "status": "succeeded"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "callback_mismatch"
    assert (await job_row(whagent, job_id))["status"] == "running"
    r = await hook(whclient, {"job_id": job_id, "kind": "other_kind", "out_job_id": "oj_w",
                              "status": "succeeded"})
    assert r.status_code == 409
    assert (await job_row(whagent, job_id))["status"] == "running"


async def test_echoed_job_id_unknown_is_404(whagent, whclient):
    r = await hook(whclient, {"job_id": "job_ghost", "kind": "media", "out_job_id": "oj_w",
                              "status": "succeeded"})
    assert r.status_code == 404


async def test_same_out_job_id_across_kinds_is_unambiguous(whagent, whclient):
    """The collision fix (§8.2): the fallback key carries kind, so one tenant
    may hand out the same handle under two kinds — each callback carries its
    kind and completes exactly one row."""
    job_a = await seed_job(whagent, out_job_id="oj_same", kind="media")
    job_b = await seed_job(whagent, out_job_id="oj_same", kind="report")
    r = await hook(whclient, {"kind": "report", "out_job_id": "oj_same", "status": "succeeded"})
    assert r.status_code == 200 and r.json()["job_id"] == job_b
    assert (await job_row(whagent, job_a))["status"] == "running"
    assert (await job_row(whagent, job_b))["status"] == "succeeded"


async def test_ambiguous_fallback_is_refused(whagent, whclient):
    """Without the old server segment, two rows sharing (kind, out_job_id) —
    e.g. the same handle in two tenants — are ambiguous: refuse (409) rather
    than guess which job the callback belongs to (docs/14 T3)."""
    await seed_job(whagent, out_job_id="oj_x2", tenant_id="acme")
    await seed_job(whagent, out_job_id="oj_x2", tenant_id="beta")
    r = await hook(whclient, {"kind": "media", "out_job_id": "oj_x2", "status": "succeeded"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "callback_ambiguous"
    rows = await db.fetchall(whagent.conn, "SELECT status FROM jobs WHERE out_job_id='oj_x2'")
    assert all(row["status"] == "running" for row in rows)


# --- auth and gating ---------------------------------------------------------------------

async def test_wrong_secret_rejected(whagent, whclient):
    job_id = await seed_job(whagent)
    r = await hook(whclient, {"kind": "media", "out_job_id": "oj_w", "status": "succeeded"}, secret="nope")
    assert r.status_code == 401
    assert (await job_row(whagent, job_id))["status"] == "running"


async def test_missing_secret_rejected(whagent, whclient):
    await seed_job(whagent)
    r = await hook(whclient, {"kind": "media", "out_job_id": "oj_w", "status": "succeeded"}, secret=None)
    assert r.status_code == 401


async def test_poll_mode_rejected_409(whagent, whclient):
    """JOB_WEBHOOK_SECRET empty => poll mode: a callback here is a
    misconfiguration (or a probe), rejected loudly (docs/14 T3)."""
    whagent.s.job_webhook_secret = ""
    r = await hook(whclient, {"kind": "media", "out_job_id": "oj_w", "status": "succeeded"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "webhook_disabled"


async def test_unknown_out_job_id_404(whagent, whclient):
    r = await hook(whclient, {"kind": "media", "out_job_id": "oj_none", "status": "succeeded"})
    assert r.status_code == 404


# --- body validation ---------------------------------------------------------------------

async def test_bad_bodies_rejected(whagent, whclient):
    await seed_job(whagent)
    for body in ({"status": "succeeded"},                                # no out_job_id
                 {"kind": "media", "status": "succeeded"},               # no out_job_id
                 {"out_job_id": "oj_w", "status": "succeeded"},          # no kind
                 {"out_job_id": "", "status": "succeeded"},              # empty id
                 {"kind": "media", "out_job_id": "oj_w"},                # no status
                 {"kind": "media", "out_job_id": "oj_w", "status": "done"}):  # unknown status
        assert (await hook(whclient, body)).status_code == 400
    r = await whclient.post("/webhook/jobs", content=b"not json",
                      headers={"X-Webhook-Secret": SECRET})
    assert r.status_code == 400


# --- poll-side behavior in webhook mode ---------------------------------------------------

async def test_poll_pass_skips_status_calls(whagent):
    """Webhook-mode jobs are never polled over HTTP (§7.4)."""
    await seed_job(whagent)
    stub = StubJobsClient()
    whagent.jobs.client = lambda: stub
    await whagent.jobs.poll_pass()
    assert stub.status_calls == []
    job = await db.fetchone(whagent.conn, "SELECT status FROM jobs WHERE out_job_id='oj_w'")
    assert job["status"] == "running"


async def test_webhook_timeout_safety_net(whagent):
    """A webhook that never arrives must not hang the job forever."""
    job_id = await seed_job(whagent, age=whagent.s.job_max_poll_duration + 1)
    await whagent.jobs.poll_pass()
    job = await job_row(whagent, job_id)
    assert job["status"] == "failed" and job["error"] == "webhook_timeout"
