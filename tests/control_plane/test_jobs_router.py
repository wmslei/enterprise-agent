"""Control-plane job router tests (docs/12 §7, §11).

Mirrors test_mcp_server.py shape: per-request auth, header pairing, live
resolution, per-system vault gate, per-user kind filtering, forwarding with the
user's vault token, error mapping, and audit.
"""

import pytest

from control_plane import db
from control_plane.errors import InternalError, Unavailable

pytestmark = pytest.mark.anyio


async def hdrs(env, session_id, run_id="run_1", key=...):
    k = env.hub.s.k_agent_jobs if key is ... else key
    h = {"Authorization": f"Bearer {k}"}
    if session_id is not None:
        h["X-Session-Id"] = session_id
        # agent_core sends the resolved agent_user_id on every tool-plane call
        # (docs/13 §5.4); the registry stands in for what back injected into the run.
        if session_id in env.sessions:
            h["X-Agent-User-Id"] = env.sessions[session_id]
    if run_id is not None:
        h["X-Run-Id"] = run_id
    return h


async def bound(env, uid, run_id="run_1", system="oa"):
    """Bind a user and register a session; returns (session_id, agent_user_id).
    Sessions live in gateway-back now; the registry stands in for the
    X-Agent-User-Id header agent_core sends (docs/13 §5.4)."""
    await env.bind(uid, system=system)
    agent_uid = env.users[uid]
    session_id = f"sess_{uid}_{system}"
    env.sessions[session_id] = agent_uid
    return session_id, agent_uid


# --- auth & transport -----------------------------------------------------------

async def test_missing_or_wrong_key_rejected(env):
    for key in (None, "wrong-key"):
        h = {"Content-Type": "application/json"}
        if key:
            h["Authorization"] = f"Bearer {key}"
        r = await env.client.get("/jobs/kinds", headers=h)
        assert r.status_code == 401, r.text


async def test_session_and_run_headers_must_come_as_pair(env):
    r = await env.client.get("/jobs/kinds", headers={"Authorization": f"Bearer {env.hub.s.k_agent_jobs}"})
    assert r.status_code == 400
    r = await env.client.get("/jobs/kinds", headers={
        "Authorization": f"Bearer {env.hub.s.k_agent_jobs}", "X-Session-Id": "s"})
    assert r.status_code == 400


# --- resolution ------------------------------------------------------------------

async def test_ghost_session_is_authorization_lost(env):
    r = await env.client.get("/jobs/kinds", headers=await hdrs(env, "sess_ghost"))
    assert r.status_code == 403 and r.json()["error"] == "authorization_lost"


# --- kind discovery (per-user filtering) -----------------------------------------

async def test_kinds_filtered_by_bound_system(env):
    oa_session, _ = await bound(env, "zhangsan", system="oa")
    r = await env.client.get("/jobs/kinds", headers=await hdrs(env, oa_session))
    assert r.status_code == 200
    kinds = r.json()["kinds"]
    assert [k["kind"] for k in kinds] == ["video", "image"]
    assert kinds[0]["description"]  # system is NOT exposed — agent_core never needs it
    assert "title" not in kinds[0]["args_schema"]

    # hr_lisi (E002) is a different person from zhangsan (E003) and never bound oa,
    # so no emp_no merge pulls an oa token in -> video (an oa kind) must be hidden.
    hr_session, _ = await bound(env, "hr_lisi", run_id="run_2", system="hr")
    r = await env.client.get("/jobs/kinds", headers=await hdrs(env, hr_session, run_id="run_2"))
    assert r.json()["kinds"] == []  # video lives on oa, which this user never bound


# --- vault gate ------------------------------------------------------------------

async def test_submit_unbound_system_requires_bind(env):
    hr_session, _ = await bound(env, "hr_zhangsan", system="hr")
    r = await env.client.post("/jobs/submit", headers=await hdrs(env, hr_session),
                              json={"kind": "video", "args": {"prompt": "x"}})
    assert r.status_code == 403
    body = r.json()
    assert body["error"] == "authorization_required" and body["system"] == "oa"
    assert "/oauth/bind?ticket=" in body["bind_url"]


async def test_submit_revoked_is_authorization_lost(env):
    session_id, agent_uid = await bound(env, "zhangsan")
    await db.run(env.hub.conn, "UPDATE vault_tokens SET status='revoked' WHERE agent_user_id=?", (agent_uid,))
    r = await env.client.post("/jobs/submit", headers=await hdrs(env, session_id),
                              json={"kind": "video", "args": {"prompt": "x"}})
    assert r.status_code == 403 and r.json()["error"] == "authorization_lost"


# --- submit + status happy path ---------------------------------------------------

async def test_submit_and_poll_lazy_completion(env, advance):
    session_id, agent_uid = await bound(env, "zhangsan")
    r = await env.client.post("/jobs/submit", headers=await hdrs(env, session_id),
                              json={"kind": "video", "args": {"prompt": "a cat", "simulate_seconds": 30},
                                    "job_id": "job_corr1"})
    assert r.status_code == 200, r.text
    out_job_id = r.json()["out_job_id"]
    assert r.json()["kind"] == "video"

    # the task was created for this user on the mock (forwarded with their token);
    # the mock only knows the external uid, so applicant_uid is "zhangsan", not the hub id
    row = await db.fetchone(env.mi, "SELECT applicant_uid, status, client_job_id FROM tasks WHERE task_id=?", (out_job_id,))
    assert row["applicant_uid"] == "zhangsan" and row["status"] == "running"
    assert row["client_job_id"] == "job_corr1"  # correlation id stored on the task

    r = await env.client.get("/jobs/status", headers=await hdrs(env, session_id),
                             params={"kind": "video", "out_job_id": out_job_id})
    assert r.json()["status"] == "running"
    assert r.json()["job_id"] == "job_corr1"  # echoed back on status

    advance(31)
    r = await env.client.get("/jobs/status", headers=await hdrs(env, session_id),
                             params={"kind": "video", "out_job_id": out_job_id})
    out = r.json()
    assert out["status"] == "succeeded"
    assert out["job_id"] == "job_corr1"  # ...still echoed after lazy settlement
    assert out["result"]["url"].endswith(f"{out_job_id}.bin")


async def test_poll_unknown_kind_and_missing_task(env):
    session_id, _ = await bound(env, "zhangsan")
    r = await env.client.get("/jobs/status", headers=await hdrs(env, session_id),
                             params={"kind": "nope", "out_job_id": "t_1"})
    assert r.status_code == 400
    r = await env.client.get("/jobs/status", headers=await hdrs(env, session_id),
                             params={"kind": "video", "out_job_id": "t_missing"})
    assert r.status_code == 404


async def test_unknown_kind_and_invalid_args_on_submit(env):
    session_id, _ = await bound(env, "zhangsan")
    r = await env.client.post("/jobs/submit", headers=await hdrs(env, session_id),
                              json={"kind": "nope", "args": {}})
    assert r.status_code == 400
    r = await env.client.post("/jobs/submit", headers=await hdrs(env, session_id),
                              json={"kind": "video", "args": {}})  # prompt required
    assert r.status_code == 400


# --- forwarding error mapping -----------------------------------------------------

async def test_internal_unavailable_maps_to_503(env, monkeypatch):
    session_id, _ = await bound(env, "zhangsan")

    class Boom:
        async def request(self, *a, **k):
            raise Unavailable("down")

    monkeypatch.setattr(env.hub.systems, "for_user", lambda uid, system: Boom())
    r = await env.client.post("/jobs/submit", headers=await hdrs(env, session_id),
                              json={"kind": "video", "args": {"prompt": "x"}})
    assert r.status_code == 503 and r.json()["error"] == "unavailable"


async def test_internal_404_maps_to_404(env, monkeypatch):
    session_id, _ = await bound(env, "zhangsan")

    class Boom:
        async def request(self, *a, **k):
            raise InternalError(404, "not_found")

    monkeypatch.setattr(env.hub.systems, "for_user", lambda uid, system: Boom())
    r = await env.client.get("/jobs/status", headers=await hdrs(env, session_id),
                             params={"kind": "video", "out_job_id": "t_x"})
    assert r.status_code == 404 and r.json()["error"] == "not_found"


@pytest.mark.parametrize("status", [401, 403])
async def test_internal_401_403_maps_to_authorization_lost(env, monkeypatch, status):
    """Backend rejecting the stored token (invalid/revoked/missing scope) must
    surface as authorization_lost so the run aborts with re-bind guidance."""
    session_id, _ = await bound(env, "zhangsan")

    class Boom:
        async def request(self, *a, **k):
            raise InternalError(status, "forbidden")

    monkeypatch.setattr(env.hub.systems, "for_user", lambda uid, system: Boom())
    r = await env.client.post("/jobs/submit", headers=await hdrs(env, session_id),
                              json={"kind": "video", "args": {"prompt": "x"}})
    assert r.status_code == 403 and r.json()["error"] == "authorization_lost"
    actions = [row["action"] for row in await db.fetchall(
        env.hub.conn, "SELECT action FROM audit_log WHERE action LIKE 'job.%'")]
    assert "job.authorization_lost" in actions


# --- audit ------------------------------------------------------------------------

async def test_submit_and_status_are_audited(env):
    session_id, agent_uid = await bound(env, "zhangsan")
    r = await env.client.post("/jobs/submit", headers=await hdrs(env, session_id),
                              json={"kind": "video", "args": {"prompt": "x", "simulate_seconds": 5}})
    out_job_id = r.json()["out_job_id"]
    await env.client.get("/jobs/status", headers=await hdrs(env, session_id),
                         params={"kind": "video", "out_job_id": out_job_id})
    actions = {row["action"]: row for row in await db.fetchall(
        env.hub.conn, "SELECT action, agent_user_id FROM audit_log WHERE action IN ('job.submit','job.status')")}
    assert actions["job.submit"]["agent_user_id"] == agent_uid
    assert actions["job.status"]["agent_user_id"] == agent_uid