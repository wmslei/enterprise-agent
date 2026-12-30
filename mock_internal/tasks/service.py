"""Task service: submit + lazy completion (docs/12 §7).

The harness (via the control-plane job router) submits {kind, args} and polls
status; everything about *how* a task completes is opaque here. Two simulation
hooks live in `args` for tests/demos: `simulate_seconds` (duration) and `fail`
(force the failed terminal state).
"""

import json

from common import clock
from common.errors import ApiError
from common.ids import new_id
from mock_internal import db

DEFAULT_DURATION = 30.0  # seconds; tests pass a tiny simulate_seconds


async def create(conn, p, kind: str, args: dict, job_id: str | None = None) -> dict:
    duration = float(args.get("simulate_seconds", DEFAULT_DURATION))
    now = clock.now()
    task_id = new_id("task")
    async with db.tx(conn):
        await db.run(
            conn,
            "INSERT INTO tasks(task_id,kind,args_json,client_job_id,applicant_uid,status,"
            "finish_at,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'running',?,?,?)",
            task_id, kind, json.dumps(args, ensure_ascii=False), job_id, p.uid,
            now + duration, now, now,
        )
    return {"task_id": task_id, "status": "running"}


async def get(conn, p, task_id: str) -> dict:
    row = await db.fetchone(conn, "SELECT * FROM tasks WHERE task_id=?", (task_id,))
    # A task belongs to its applicant; others get 404 (never leak existence).
    if not row or row["applicant_uid"] != p.uid:
        raise ApiError(404, "not_found", "task not found")
    if row["status"] == "running" and clock.now() >= row["finish_at"]:
        await _settle(conn, row)
        row = await db.fetchone(conn, "SELECT * FROM tasks WHERE task_id=?", (task_id,))
    out = {"status": row["status"]}
    if row["client_job_id"]:
        out["job_id"] = row["client_job_id"]  # echoed correlation id (docs/12 §7.4)
    if row["status"] == "succeeded":
        out["result"] = json.loads(row["result_json"]) if row["result_json"] else None
    elif row["status"] == "failed":
        out["error"] = row["error"] or "task failed"
    return out


async def _settle(conn, row) -> None:
    """Flip a due running task to its terminal state (idempotent: the conditional
    UPDATE means concurrent readers settle it at most once)."""
    args = json.loads(row["args_json"]) if row["args_json"] else {}
    now = clock.now()
    if args.get("fail"):
        await db.run(
            conn,
            "UPDATE tasks SET status='failed', error=?, updated_at=? WHERE task_id=? AND status='running'",
            "simulated failure", now, row["task_id"],
        )
    else:
        result = {"kind": row["kind"], "url": f"https://mock-media.example/{row['task_id']}.bin"}
        await db.run(
            conn,
            "UPDATE tasks SET status='succeeded', result_json=?, updated_at=? "
            "WHERE task_id=? AND status='running'",
            json.dumps(result, ensure_ascii=False), now, row["task_id"],
        )