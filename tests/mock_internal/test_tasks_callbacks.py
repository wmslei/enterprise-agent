"""Task callback worker tests (docs/12 §7.4, mock side).

process_due is the worker's body: settle due tasks, then push terminal ones
to the configured agent webhook. These tests drive it directly (no Worker
loop) with an httpx.MockTransport receiver that captures the callbacks.
"""

import json
from types import SimpleNamespace

import httpx
import pytest

from mock_internal import db
from mock_internal.tasks import callbacks, service

pytestmark = pytest.mark.anyio

HOOK_URL = "http://agent.test/webhook/jobs/hub"
P = SimpleNamespace(uid="zhangsan")


@pytest.fixture
async def wh_settings(settings):
    settings.jobs_webhook_url = HOOK_URL
    settings.jobs_webhook_secret = "s3cret"
    return settings


def _receiver(posts, status=200):
    def handler(request):
        posts.append(request)
        return httpx.Response(status, json={"ok": True})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_settles_and_notifies(conn, wh_settings, advance):
    t = await service.create(conn, P, "media", {"simulate_seconds": 5})
    advance(6)  # cross finish_at
    posts: list = []
    async with _receiver(posts) as c:
        await callbacks.process_due(conn, wh_settings, c)
    assert len(posts) == 1
    assert posts[0].headers["x-webhook-secret"] == "s3cret"
    assert json.loads(posts[0].content) == {
        "out_job_id": t["task_id"], "kind": "media", "status": "succeeded",
        "result": {"kind": "media", "url": f"https://mock-media.example/{t['task_id']}.bin"}}
    row = await db.fetchone(conn, "SELECT notified FROM tasks WHERE task_id=?", t["task_id"])
    assert row["notified"] == 1


async def test_callback_echoes_correlation_job_id(conn, wh_settings, advance):
    """A task submitted with agent_core's job_id carries it back in the payload
    so the receiver can correlate by primary key (docs/12 §7.4)."""
    t = await service.create(conn, P, "media", {"simulate_seconds": 5}, job_id="job_abc123")
    assert t["task_id"]  # mock's own handle is separate
    advance(6)
    posts: list = []
    async with _receiver(posts) as c:
        await callbacks.process_due(conn, wh_settings, c)
    assert json.loads(posts[0].content)["job_id"] == "job_abc123"


async def test_not_due_yet_is_untouched(conn, wh_settings):
    t = await service.create(conn, P, "media", {"simulate_seconds": 30})
    posts: list = []
    async with _receiver(posts) as c:
        await callbacks.process_due(conn, wh_settings, c)
    assert posts == []
    row = await db.fetchone(conn, "SELECT status, notified FROM tasks WHERE task_id=?", t["task_id"])
    assert row["status"] == "running" and row["notified"] == 0


async def test_failed_task_reports_error(conn, wh_settings, advance):
    t = await service.create(conn, P, "media", {"fail": True, "simulate_seconds": 5})
    advance(6)
    posts: list = []
    async with _receiver(posts) as c:
        await callbacks.process_due(conn, wh_settings, c)
    assert json.loads(posts[0].content) == {
        "out_job_id": t["task_id"], "kind": "media", "status": "failed", "error": "simulated failure"}


async def test_notified_task_is_not_pushed_twice(conn, wh_settings, advance):
    await service.create(conn, P, "media", {"simulate_seconds": 5})
    advance(6)
    posts: list = []
    async with _receiver(posts) as c:
        await callbacks.process_due(conn, wh_settings, c)
        await callbacks.process_due(conn, wh_settings, c)  # second pass
    assert len(posts) == 1


async def test_transient_failure_retries_after_backoff(conn, wh_settings, advance):
    await service.create(conn, P, "media", {"simulate_seconds": 5})
    advance(6)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200 if calls["n"] > 1 else 500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await callbacks.process_due(conn, wh_settings, c)   # attempt 1 -> 500
        assert calls["n"] == 1
        await callbacks.process_due(conn, wh_settings, c)   # gated by BACKOFF[0]=1s
        assert calls["n"] == 1
        advance(1)
        await callbacks.process_due(conn, wh_settings, c)   # attempt 2 -> 200
    assert calls["n"] == 2
    row = await db.fetchone(conn, "SELECT notified FROM tasks")
    assert row["notified"] == 1


async def test_permanent_401_gives_up_immediately(conn, wh_settings, advance):
    await service.create(conn, P, "media", {"simulate_seconds": 5})
    advance(6)
    posts: list = []
    async with _receiver(posts, status=401) as c:
        await callbacks.process_due(conn, wh_settings, c)
        advance(600)  # even past every backoff step
        await callbacks.process_due(conn, wh_settings, c)
    assert len(posts) == 1  # no retry after a permanent rejection
    row = await db.fetchone(conn, "SELECT notified, notify_attempts FROM tasks")
    assert row["notified"] == 0
    assert row["notify_attempts"] == callbacks.MAX_ATTEMPTS