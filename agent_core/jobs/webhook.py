"""Job status webhooks (docs/12 §7.4, §7.6): job servers push terminal statuses.

One global router, one endpoint per job server: POST /webhook/jobs/<server>.
This endpoint is INTRANET-ONLY: external job servers never reach agent_core
directly. In the target topology they push to the control plane's relay edge
(POST /webhooks/jobs/{server}), which validates its own copy of the secret and
forwards the request here verbatim over the intranet; this endpoint then
re-validates and applies the callback.

The <server> path segment selects the registry entry, whose `webhook_secret`
validates the X-Webhook-Secret header (constant-time compare). This endpoint
sits OUTSIDE the bearer command router in app.py — callers here are the relay
(forwarding job servers), not the agent's own control plane command plane, so
they authenticate with the per-server shared secret instead.

Body: {"job_id"?: str, "kind": str, "out_job_id": str,
       "status": "running"|"succeeded"|"failed", "result"?: any, "error"?: str}

`kind` and `out_job_id` are required. `job_id` is agent_core's own id,
generated at submit and handed to the job server, which echoes it back here
(docs/12 §7.4): when present it is the primary lookup key (primary key =
single row) and the echoed kind/out_job_id must agree with the row — a
disagreement means a cross-wired or forged callback, refused with 409. When
absent (legacy senders), the job is located by (server, kind, out_job_id) —
the unique index (§8.2) makes that single-row too. Terminal transitions go
through JobManager.apply_callback, whose conditional UPDATE makes replayed or
out-of-order deliveries idempotent: a duplicate callback after the job is
terminal changes nothing and never double-delivers the completion run.
"""

import hmac

from fastapi import APIRouter, Request

from agent_core import db
from common.errors import ApiError

router = APIRouter()


@router.post("/webhook/jobs/{server}")
async def job_webhook(server: str, request: Request):
    agent = request.app.state.agent
    cfg = next((c for c in agent.job_plane.servers if c.name == server), None)
    if cfg is None:
        raise ApiError(404, "not_found", f"job server {server!r} not in registry")
    if cfg.mode != "webhook":
        # Server exists but polls: it has no reason to push, so a callback
        # here is a misconfiguration (or a probe) — reject it loudly.
        raise ApiError(409, "server_not_webhook",
                       f"job server {server!r} is in poll mode; it should not send webhooks")
    sent = request.headers.get("X-Webhook-Secret", "")
    if not hmac.compare_digest(sent, cfg.webhook_secret):
        raise ApiError(401, "unauthorized", "invalid or missing X-Webhook-Secret")

    try:
        body = await request.json()
    except Exception:
        raise ApiError(400, "bad_request", "body must be a JSON object")
    if not isinstance(body, dict):
        raise ApiError(400, "bad_request", "body must be a JSON object")
    out_job_id = body.get("out_job_id")
    kind = body.get("kind")
    status = body.get("status")
    job_id = body.get("job_id")
    if not isinstance(out_job_id, str) or not out_job_id:
        raise ApiError(400, "bad_request", "'out_job_id' must be a non-empty string")
    if not isinstance(kind, str) or not kind:
        raise ApiError(400, "bad_request", "'kind' must be a non-empty string")
    if status not in ("running", "succeeded", "failed"):
        raise ApiError(400, "bad_request", "'status' must be one of running/succeeded/failed")
    if job_id is not None and (not isinstance(job_id, str) or not job_id):
        raise ApiError(400, "bad_request", "'job_id' must be a non-empty string")

    if job_id:
        # Correlation path: the echoed local job id is the primary key.
        job = await db.fetchone(agent.conn, "SELECT * FROM jobs WHERE job_id=?", (job_id,))
        if job is None:
            raise ApiError(404, "not_found", f"no job with job_id {job_id!r}")
        job = dict(job)
        if job["server"] != server or job["kind"] != kind or job["out_job_id"] != out_job_id:
            raise ApiError(409, "callback_mismatch",
                           f"callback for job {job_id!r} disagrees with the job row "
                           f"(server/kind/out_job_id); refusing to apply")
    else:
        # Legacy fallback (no echoed correlation id): the unique
        # (server, kind, out_job_id) index (§8.2) keeps this single-row.
        job = await db.fetchone(agent.conn,
                                "SELECT * FROM jobs WHERE server=? AND kind=? AND out_job_id=?",
                                (server, kind, out_job_id))
        if job is None:
            raise ApiError(404, "not_found",
                           f"no job for server {server!r} kind {kind!r} "
                           f"with out_job_id {out_job_id!r}")
        job = dict(job)
    await agent.jobs.apply_callback(job, status, body)
    return {"ok": True, "job_id": job["job_id"], "status": status}