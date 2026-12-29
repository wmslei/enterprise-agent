import pytest

pytestmark = pytest.mark.anyio

TASK_SCOPE = "tasks"


async def _submit(client, headers, kind="media", **args):
    r = await client.post("/oa/api/tasks", headers=headers, json={"kind": kind, "args": args})
    assert r.status_code == 201, r.text
    return r.json()


async def test_submit_and_lazy_completion(client, auth, advance):
    h = await auth("zhangsan", TASK_SCOPE)
    body = await _submit(client, h, "media", simulate_seconds=30)
    assert body["status"] == "running"
    task_id = body["task_id"]

    # Still running before finish_at.
    r = await client.get(f"/oa/api/tasks/{task_id}", headers=h)
    assert r.status_code == 200 and r.json()["status"] == "running"

    advance(31)  # cross finish_at; first read settles it.
    r = await client.get(f"/oa/api/tasks/{task_id}", headers=h)
    out = r.json()
    assert out["status"] == "succeeded"
    assert out["result"] == {"kind": "media", "url": f"https://mock-media.example/{task_id}.bin"}


async def test_settle_is_idempotent(client, auth, advance):
    h = await auth("lisi", TASK_SCOPE)
    task_id = (await _submit(client, h, "media", simulate_seconds=5))["task_id"]
    advance(10)
    first = (await client.get(f"/oa/api/tasks/{task_id}", headers=h)).json()
    second = (await client.get(f"/oa/api/tasks/{task_id}", headers=h)).json()
    assert first == second and first["status"] == "succeeded"


async def test_simulated_failure(client, auth, advance):
    h = await auth("zhangsan", TASK_SCOPE)
    task_id = (await _submit(client, h, "media", fail=True, simulate_seconds=5))["task_id"]
    advance(10)
    out = (await client.get(f"/oa/api/tasks/{task_id}", headers=h)).json()
    assert out["status"] == "failed" and out["error"] == "simulated failure"


async def test_other_user_cannot_see_task(client, auth):
    h = await auth("zhangsan", TASK_SCOPE)
    task_id = (await _submit(client, h, "media"))["task_id"]
    r = await client.get(f"/oa/api/tasks/{task_id}", headers=await auth("lisi", TASK_SCOPE))
    assert r.status_code == 404  # never leak existence


async def test_missing_scope_denied(client, auth):
    h = await auth("zhangsan", "profile")  # explicitly restricted: no "tasks" scope
    r = await client.post("/oa/api/tasks", headers=h, json={"kind": "media", "args": {}})
    assert r.status_code == 403


async def test_wrong_system_token_denied(client, auth):
    # A valid hr token (different system) must be rejected by the oa endpoint.
    h = await auth("hr_zhangsan", "employees:read", system="hr")
    r = await client.post("/oa/api/tasks", headers=h, json={"kind": "media", "args": {}})
    assert r.status_code == 403