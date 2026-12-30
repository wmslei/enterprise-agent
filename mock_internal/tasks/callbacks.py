"""Task status callback worker (docs/12 §7.4): the webhook-mode counterpart
of lazy settlement.

In poll mode nobody needs to be active: agent_core polls GET /oa/api/tasks/{id}
and the task settles on read. In webhook mode agent_core stops polling, so a
worker here does the two jobs that used to happen at GET time:

1. settle due tasks (the same idempotent conditional UPDATE as service._settle)
2. POST the terminal status to the configured webhook URL — in the target
   topology this is the control plane's relay edge (docs/12 §7.6), which
   validates the X-Webhook-Secret header and forwards to agent_core over the
   intranet — retrying with the outbox's backoff shape.

The whole module is inert unless Settings.jobs_webhook_url is set, so poll
mode deployments see zero behavior change (the tasks table's notify columns
just stay at their defaults).
"""

import asyncio
import json
import logging

import aiosqlite
import httpx

from common import clock
from mock_internal import db
from mock_internal.tasks import service

log = logging.getLogger("mock_internal.tasks")

BACKOFF = [1, 5, 30, 120, 600]
MAX_ATTEMPTS = 8


def _payload(row: aiosqlite.Row) -> dict:
    out = {"out_job_id": row["task_id"], "kind": row["kind"], "status": row["status"]}
    if row["status"] == "succeeded":
        out["result"] = json.loads(row["result_json"]) if row["result_json"] else None
    elif row["status"] == "failed":
        out["error"] = row["error"] or "task failed"
    if row["client_job_id"]:
        out["job_id"] = row["client_job_id"]  # echoed correlation id (docs/12 §7.4)
    return out


async def notify_one(conn: aiosqlite.Connection, row: aiosqlite.Row, settings, client: httpx.AsyncClient) -> str:
    body = json.dumps(_payload(row), ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json", "X-Webhook-Secret": settings.jobs_webhook_secret}
    status, error = None, None
    try:
        resp = await client.post(settings.jobs_webhook_url, content=body, headers=headers)
        status = resp.status_code
    except httpx.HTTPError as e:
        error = f"{type(e).__name__}: {e}"

    if status is not None and 200 <= status < 300:
        await db.run(conn, "UPDATE tasks SET notified=1 WHERE task_id=?", row["task_id"])
        return "sent"
    attempts = row["notify_attempts"] + 1
    error = error or f"HTTP {status}"
    # 401/404/409 (bad secret, unknown server/job, poll-mode server) will not
    # fix themselves by retrying — mark exhausted so the due-query skips it.
    permanent = status is not None and status in (401, 404, 409)
    if permanent:
        attempts = MAX_ATTEMPTS
    if permanent or attempts >= MAX_ATTEMPTS:
        await db.run(conn, "UPDATE tasks SET notify_attempts=? WHERE task_id=?", attempts, row["task_id"])
        log.warning("task callback %s after %d attempts: %s %s",
                    "gave up" if permanent else "exhausted retries", attempts, row["task_id"], error)
        return "dead"
    delay = BACKOFF[min(attempts - 1, len(BACKOFF) - 1)]
    await db.run(conn, "UPDATE tasks SET notify_attempts=? WHERE task_id=?", attempts, row["task_id"])
    return "pending"


async def process_due(conn: aiosqlite.Connection, settings, client: httpx.AsyncClient, limit: int = 50) -> int:
    """Settle every due task, then push the terminal ones that aren't notified.

    Called only when jobs_webhook_url is configured (the Worker enforces that;
    tests call this directly). Settlement here is the same idempotent
    conditional UPDATE the GET path uses, so a task already settled by a
    reader is not touched twice.
    """
    now = clock.now()
    rows = await db.fetchall(
        conn,
        "SELECT * FROM tasks WHERE status='running' AND finish_at<=? ORDER BY finish_at LIMIT ?",
        now, limit,
    )
    settled = 0
    for row in rows:
        await service._settle(conn, row)
        settled += 1

    rows = await db.fetchall(
        conn,
        "SELECT * FROM tasks WHERE status!='running' AND notified=0 AND notify_attempts<? "
        "ORDER BY updated_at LIMIT ?",
        MAX_ATTEMPTS, limit,
    )
    for row in rows:
        # Backoff gate per attempt count (same schedule as the outbox),
        # checked here instead of a next_attempt_at column — the mock keeps
        # its schema minimal and updated_at records the last attempt.
        # First attempt (attempts=0) is due immediately, like the outbox.
        delay = 0 if row["notify_attempts"] == 0 else BACKOFF[min(row["notify_attempts"] - 1, len(BACKOFF) - 1)]
        if clock.now() < row["updated_at"] + delay:
            continue
        await notify_one(conn, row, settings, client)
    return settled


class Worker:
    """Mirrors events.outbox.Worker. Started only when webhook mode is on."""

    def __init__(self, settings):
        self.settings = settings
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="task-callback-worker")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        conn = await db.connect(self.settings.db_path)
        async with httpx.AsyncClient(timeout=5.0) as client:
            while not self._stop.is_set():
                try:
                    await process_due(conn, self.settings, client)
                except Exception:
                    log.exception("task callback worker error")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
        await conn.close()