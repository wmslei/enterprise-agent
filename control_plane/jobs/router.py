"""Panel job router (docs/12 §7): agent_core → panel → internal task API.

Layer-one surface (docs/12 §7.1), same auth shape as /mcp:
  GET  /jobs/kinds                       → kinds the resolved user may use
  POST /jobs/submit       {kind, args}   → {out_job_id, kind}
  GET  /jobs/status?kind=&out_job_id=    → {status, result?, error?}

Auth: `Authorization: Bearer ${K_AGENT_JOBS}` + `X-Session-Id`/`X-Run-Id` pair.
`X-Tenant-Id` (docs/14 §2) selects the tenant's job-kind config; a missing
header means the 'default' tenant. An unknown tenant or an invalid config
sees no kinds at all, and kind lookups fail identically to "unknown kind"
(docs/14 §5: never distinguish missing from not-allowed).
The agent-side token for this router is its JOB_TOKEN (docs/14 T3: single
endpoint, no registry file); K_AGENT_JOBS here is the hub-side half of that
pair.
Every request resolves the user live (never cached), gates on the kind's system
vault status, and forwards with the user's vault token (docs/12 §7.2). The
panel is stateless for jobs — persistence lives in agent_core (§8.2).
"""

import logging

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from common.errors import ApiError
from control_plane.errors import AuthorizationLost, InternalError, Unavailable
from control_plane.jobs.registry import JobKind
from control_plane.tenants import DEFAULT_TENANT_ID, acl_allows, resolve_tenant

log = logging.getLogger("control_plane")

router = APIRouter()


async def _tenant_kinds(hub, request: Request, agent_user_id: str | None = None) -> dict[str, JobKind]:
    """Kind lookup for this request's tenant; empty when the tenant is unknown
    or its config is invalid (docs/14 §5). Layer-one ACL (docs/14 §4.2, T4)
    drops kinds the calling user may not use — a denied kind is indistinguishable
    from a missing one at every endpoint below."""
    tenant_id = request.headers.get("X-Tenant-Id") or DEFAULT_TENANT_ID
    tcfg = await resolve_tenant(hub, tenant_id)
    if tcfg is None:
        return {}
    return {k.kind: k for k in tcfg.job_kinds if acl_allows(tcfg.acl, "job_kinds", k.kind, agent_user_id)}


def _err(status: int, error: str, *, data: dict | None = None, **extra) -> JSONResponse:
    body = {"error": error, **extra}
    if data is not None:
        # agent_core reads this as the gate payload (docs/12 §7.2):
        # authorization_lost -> body["data"], authorization_required -> whole body.
        body["data"] = data
    return JSONResponse(body, status_code=status)


async def _authenticate(hub, request: Request):
    """Bearer + session/run pair check; returns (session_id, run_id, agent_user_id)."""
    if request.headers.get("Authorization", "") != f"Bearer {hub.s.k_agent_jobs}":
        await hub.audit.write(None, "jobs", "security.invalid_credentials")
        raise ApiError(401, "unauthorized", "invalid or missing bearer token")
    session_id = request.headers.get("X-Session-Id")
    run_id = request.headers.get("X-Run-Id")
    if not session_id or not run_id:  # must appear as a pair (docs/05 §7.2)
        raise ApiError(400, "bad_request", "X-Session-Id and X-Run-Id are required together")
    return session_id, run_id, request.headers.get("X-Agent-User-Id")


async def _resolve(hub, agent_user_id: str | None, run_id: str):
    try:
        return await hub.mcp_resolver.resolve(agent_user_id, run_id)
    except AuthorizationLost:
        await hub.audit.write(None, "jobs", "authorization_lost", agent_user_id or "")
        return None


async def _gate(hub, uid: str, kind: JobKind, actor: str, tenant_id: str):
    """Per-system vault gate (docs/10 §7). Returns an error response, or None
    when the user may proceed (vault status == active)."""
    vstatus = await hub.vault.status(uid, kind.system)
    display = hub.s.systems[kind.system].display_name
    if vstatus in (None, "pending_bind"):
        ticket = await hub.identity.create_ticket("bind", kind.system, agent_user_id=uid, tenant_id=tenant_id)
        bind_url = f"{hub.s.hub_public_url}/oauth/bind?ticket={ticket}"
        await hub.audit.write(uid, actor, "job.authorization_required", kind.kind,
                              {"status": "authorization_required", "system": kind.system})
        return _err(403, "authorization_required", system=kind.system, bind_url=bind_url, display=display)
    if vstatus == "revoked":
        ticket = await hub.identity.create_ticket("reauth", kind.system, agent_user_id=uid, tenant_id=tenant_id)
        reauth_url = f"{hub.s.hub_public_url}/oauth/reauth?ticket={ticket}"
        await hub.audit.write(uid, actor, "job.authorization_lost", kind.kind, {"status": "authorization_lost"})
        return _err(403, "authorization_lost", data={"system": kind.system, "reauth_url": reauth_url})
    return None


async def _forward_error(hub, uid: str, actor: str, kind: JobKind, e: Exception, tenant_id: str):
    if isinstance(e, AuthorizationLost):
        await hub.audit.write(uid, actor, "job.authorization_lost", kind.kind, {"status": "authorization_lost"})
        ticket = await hub.identity.create_ticket("reauth", kind.system, agent_user_id=uid, tenant_id=tenant_id)
        reauth_url = f"{hub.s.hub_public_url}/oauth/reauth?ticket={ticket}"
        return _err(403, "authorization_lost", data={"system": kind.system, "reauth_url": reauth_url})
    if isinstance(e, Unavailable):
        await hub.audit.write(uid, actor, "job.unavailable", kind.kind, {"status": "unavailable"})
        return _err(503, "unavailable")
    if isinstance(e, InternalError):
        if e.status in (401, 403):
            # The backend rejected the stored token (invalid/expired/revoked or
            # missing scope): surface it as authorization_lost so the run aborts
            # with re-bind guidance instead of a generic internal error.
            await hub.audit.write(uid, actor, "job.authorization_lost", kind.kind,
                                  {"status": "authorization_lost", "backend_status": e.status,
                                   "backend_code": e.code})
            ticket = await hub.identity.create_ticket("reauth", kind.system, agent_user_id=uid,
                                                      tenant_id=tenant_id)
            reauth_url = f"{hub.s.hub_public_url}/oauth/reauth?ticket={ticket}"
            return _err(403, "authorization_lost", data={"system": kind.system, "reauth_url": reauth_url})
        await hub.audit.write(uid, actor, "job.internal_error", kind.kind, {"status": f"http_{e.status}"})
        if e.status == 404:
            return _err(404, "not_found")
        return _err(502, "internal_error")
    log.exception("job forward failed for kind %s", kind.kind)
    return _err(502, "internal_error")


@router.get("/jobs/kinds")
async def list_kinds(request: Request):
    hub = request.app.state.hub
    session_id, run_id, agent_user_id = await _authenticate(hub, request)
    user = await _resolve(hub, agent_user_id, run_id)
    if user is None:
        return _err(403, "authorization_lost")

    # per-user filtering (docs/12 §7.3): only kinds whose system is bound+active.
    out = []
    for kind in (await _tenant_kinds(hub, request, user.agent_user_id)).values():
        if await hub.vault.status(user.agent_user_id, kind.system) == "active":
            # `system` stays in the tenant config (gating above); it is not
            # part of the discovery payload — agent_core never needs it.
            out.append({"kind": kind.kind, "description": kind.description,
                        "args_schema": kind.args_schema()})
    return JSONResponse({"kinds": out})


@router.post("/jobs/submit")
async def submit(request: Request):
    hub = request.app.state.hub
    session_id, run_id, agent_user_id = await _authenticate(hub, request)
    user = await _resolve(hub, agent_user_id, run_id)
    if user is None:
        return _err(403, "authorization_lost")

    try:
        body = await request.json()
    except ValueError:
        return _err(400, "bad_request", message="invalid json body")
    if not isinstance(body, dict):
        return _err(400, "bad_request", message="body must be an object")

    kind = None
    if isinstance(body.get("kind"), str):
        kind = (await _tenant_kinds(hub, request, user.agent_user_id)).get(body["kind"])
    if kind is None:
        return _err(400, "bad_request", message=f"unknown job kind: {body.get('kind')!r}")
    args = body.get("args") or {}
    if not isinstance(args, dict):
        return _err(400, "bad_request", message="args must be an object")
    # Optional correlation id (docs/12 §7.4): agent_core's local job id, passed
    # through to the internal system, which echoes it back on status and
    # callbacks so agent_core can correlate by primary key.
    job_id = body.get("job_id")
    if job_id is not None and (not isinstance(job_id, str) or not job_id):
        return _err(400, "bad_request", message="job_id must be a non-empty string")
    try:
        args = kind.args_model.model_validate(args).model_dump(exclude_none=True)
    except ValidationError:
        return _err(400, "bad_request", message="args do not match the kind schema")

    actor = f"jobs:{user.run_id}"
    tenant_id = request.headers.get("X-Tenant-Id") or DEFAULT_TENANT_ID
    denied = await _gate(hub, user.agent_user_id, kind, actor, tenant_id)
    if denied is not None:
        return denied

    try:
        payload = {"kind": kind.kind, "args": args}
        if job_id:
            payload["job_id"] = job_id
        out = await hub.systems.for_user(user.agent_user_id, kind.system).request(
            "POST", kind.submit_path, json=payload)
        await hub.audit.write(user.agent_user_id, actor, "job.submit", kind.kind, {"status": "ok"})
        return JSONResponse({"out_job_id": out["task_id"], "kind": kind.kind})
    except Exception as e:  # AuthorizationLost / InternalError / Unavailable / other
        return await _forward_error(hub, user.agent_user_id, actor, kind, e, tenant_id)


@router.get("/jobs/status")
async def status(request: Request, kind: str = Query(...), out_job_id: str = Query(...)):
    hub = request.app.state.hub
    session_id, run_id, agent_user_id = await _authenticate(hub, request)
    user = await _resolve(hub, agent_user_id, run_id)
    if user is None:
        return _err(403, "authorization_lost")

    jd = (await _tenant_kinds(hub, request, user.agent_user_id)).get(kind)
    if jd is None:
        return _err(400, "bad_request", message=f"unknown job kind: {kind!r}")

    actor = f"jobs:{user.run_id}"
    tenant_id = request.headers.get("X-Tenant-Id") or DEFAULT_TENANT_ID
    denied = await _gate(hub, user.agent_user_id, jd, actor, tenant_id)
    if denied is not None:
        return denied

    try:
        out = await hub.systems.for_user(user.agent_user_id, jd.system).request(
            "GET", jd.status_path.format(out_job_id=out_job_id))
        await hub.audit.write(user.agent_user_id, actor, "job.status", jd.kind, {"status": out.get("status")})
        return JSONResponse(out)
    except Exception as e:
        return await _forward_error(hub, user.agent_user_id, actor, jd, e, tenant_id)