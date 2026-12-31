"""Job status webhooks (docs/12 §7.4, §7.6, docs/14 T3): the panel relay pushes
terminal statuses.

One global router, one endpoint: POST /webhook/jobs. This endpoint is
INTRANET-ONLY: the control plane's relay edge (POST /webhooks/jobs) validates
its own copy of the shared secret and forwards the request here verbatim over
the intranet; this endpoint then re-validates and applies the callback.

The shared secret (agent's JOB_WEBHOOK_SECRET, constant-time compare against
X-Webhook-Secret) selects nothing but authenticity — the server registry is
gone (docs/14 T3). When JOB_WEBHOOK_SECRET is empty the deployment is in poll
mode and pushes here are a misconfiguration, rejected with 409.

Body: {"job_id"?: str, "kind": str, "out_job_id": str,
       "status": "running"|"succeeded"|"failed", "result"?: any, "error"?: str}

`kind` and `out_job_id` are required. `job_id` is agent_core's own id,
generated at submit and handed through to the panel, which echoes it back here
(docs/12 §7.4): when present it is the primary lookup key (primary key =
single row) and the echoed kind/out_job_id must agree with the row — a
disagreement means a cross-wired or forged callback, refused with 409. When
absent (legacy senders), the job is located by (kind, out_job_id): with a
single tenant's worth of jobs that is normally unique too, but without the old
server segment a collision across kinds/tenants is possible — ambiguous
matches are refused (409) rather than guessing a victim job. Terminal
transitions go through JobManager.apply_callback, whose conditional UPDATE
makes replayed or out-of-order deliveries idempotent: a duplicate callback
after the job is terminal changes nothing and never double-delivers the
completion run.
"""

import hmac

from fastapi import APIRouter, Request

from agent_core import db
from common.errors import ApiError

router = APIRouter()


@router.post("/webhook/jobs")
async def job_webhook(request: Request):
    agent = request.app.state.agent
    secret = agent.s.job_webhook_secret
    if not secret:
        # Poll-mode deployment: nothing has this secret to push with, so any
        # callback here is a misconfiguration (or a probe) — reject loudly.
        raise ApiError(409, "webhook_disabled",
                       "JOB_WEBHOOK_SECRET is not configured; this agent is in poll mode")
    sent = request.headers.get("X-Webhook-Secret", "")
    if not hmac.compare_digest(sent, secret):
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
        if job["kind"] != kind or job["out_job_id"] != out_job_id:
            raise ApiError(409, "callback_mismatch",
                           f"callback for job {job_id!r} disagrees with the job row "
                           f"(kind/out_job_id); refusing to apply")
    else:
        # Legacy fallback (no echoed correlation id): locate by (kind,
        # out_job_id). The old per-server segment no longer disambiguates, so
        # more than one match is ambiguous — refuse rather than guess which
        # job (and tenant) the callback belongs to.
        rows = await db.fetchall(
            agent.conn, "SELECT * FROM jobs WHERE kind=? AND out_job_id=?", (kind, out_job_id))
        if not rows:
            raise ApiError(404, "not_found",
                           f"no job for kind {kind!r} with out_job_id {out_job_id!r}")
        if len(rows) > 1:
            raise ApiError(409, "callback_ambiguous",
                           f"{len(rows)} jobs match kind {kind!r} + out_job_id {out_job_id!r}; "
                           f"refusing to guess (senders should echo job_id)")
        job = dict(rows[0])
    await agent.jobs.apply_callback(job, status, body)
    return {"ok": True, "job_id": job["job_id"], "status": status}
