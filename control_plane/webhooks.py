"""Webhook endpoints (docs/08 §4, docs/10 §8.3, docs/12 §7.6): gateway / system /
agent event ingestion plus the job-server callback relay edge.

Each event endpoint verifies its own per-direction HMAC secret, validates the
envelope, dedupes via the inbox, resolves the agent_user, then enqueues for
serial consumption. System events arrive at the dynamic /webhooks/systems/{system}
route, one secret and one event registry per configured system. The job callback
relay (/webhooks/jobs/{server}) is a dumb pipe, not an event: agent_core is
intranet-only, so external job servers push here and the hub forwards verbatim.
"""

import hmac
import json

import httpx
from fastapi import APIRouter, Request, Response
from pydantic import ValidationError

from common import signing
from common.errors import ApiError
from common.models import (CONNECTION_EVENTS, SYSTEM_EVENTS, AgentEvent, Envelope)

router = APIRouter()

APPROVAL_TARGET_TYPE = "approval_decision"


def _validate(model, data: dict) -> dict:
    try:
        return model.model_validate(data).model_dump(mode="json")
    except ValidationError as e:
        raise ApiError(422, "validation_error", "invalid event data",
                       {"errors": [{"loc": list(x["loc"]), "msg": x["msg"]} for x in e.errors()]})


async def _receive(request: Request, source: str, secret: str, registry: dict | None):
    hub = request.app.state.hub
    raw = await request.body()
    if not signing.verify(secret, request.headers.get("X-Timestamp"), request.headers.get("X-Signature"), raw):
        await hub.audit.write(None, "webhook", "security.invalid_signature", source)
        raise ApiError(401, "invalid_signature", "invalid signature")
    try:
        env = Envelope.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        raise ApiError(422, "validation_error", "invalid envelope")
    if registry is not None:
        model = registry.get(env.type)
        if model is None:
            await hub.audit.write(None, "webhook", "system_event.ignored", source,
                                  {"reason": "unknown_event_type", "type": env.type})
            raise ApiError(422, "unknown_event_type", f"unknown event type for this endpoint: {env.type}")
        data = _validate(model, env.data)
    else:
        data = env.data if isinstance(env.data, dict) else {}
    if await hub.inbox.seen(source, env.event_id):
        return {"accepted": True}
    await _route(hub, source, env, data)
    return {"accepted": True}


async def _route(hub, source: str, env: Envelope, data: dict, session_id: str | None = None,
                 run_id: str | None = None) -> None:
    async def put(uid, status="pending"):
        await hub.inbox.enqueue(source, env.event_id, env.type, uid, data, status,
                                run_id=run_id, session_id=session_id)

    if source == "agent":
        # agent events carry session_id on the envelope; resolve to agent_user via user_sessions
        session_id = session_id or data.get("session_id")
        uid = await hub.sessions.by_session(session_id) if session_id else None
        if uid is None:
            await hub.audit.write(None, "webhook", "agent_event.ignored", env.type,
                                  {"reason": "unknown_session", "session_id": session_id})
            await put(None, "ignored")
        else:
            await put(uid)
        return

    if source == "gateway":
        uid = data["agent_user_id"]
        if await hub.identity.get(uid) is None:
            await hub.audit.write(None, "webhook", "security.unknown_agent_user", env.type)
            await put(None, "ignored")
        else:
            await put(uid)
        return

    # system events carry per-system uids; map them to agent users (map B)
    if env.type == "approval.changed":
        rows = await hub.pending.pending_for_target(APPROVAL_TARGET_TYPE, data["approval_id"])
        uids = {r["agent_user_id"] for r in rows}
        applicant = await hub.identity.by_external_uid(source, data["applicant_uid"])
        if applicant:
            uids.add(applicant)  # notify the applicant of the outcome, not just the card holder
        uids = sorted(uids)
    else:
        key = "approver_uid" if env.type == "approval.created" else "uid"
        mapped = await hub.identity.by_external_uid(source, data[key])
        uids = [mapped] if mapped else []
    if not uids:
        await hub.audit.write(None, "webhook", "system_event.ignored", env.type, {"reason": "no_mapping"})
        await put(None, "ignored")
        return
    for u in uids:
        await put(u)


@router.post("/webhooks/gateway", status_code=202)
async def gateway_webhook(request: Request):
    hub = request.app.state.hub
    return await _receive(request, "gateway", hub.s.k_gateway_to_hub, CONNECTION_EVENTS)


@router.post("/webhooks/systems/{system}", status_code=202)
async def system_webhook(request: Request, system: str):
    hub = request.app.state.hub
    cfg = hub.s.systems.get(system)
    if cfg is None:
        raise ApiError(404, "not_found", f"unknown system: {system}")
    return await _receive(request, system, cfg.webhook_secret, SYSTEM_EVENTS.get(system, {}))


@router.post("/webhooks/agent", status_code=202)
async def agent_webhook(request: Request):
    hub = request.app.state.hub
    raw = await request.body()
    if not signing.verify(hub.s.k_agent_to_hub, request.headers.get("X-Timestamp"),
                          request.headers.get("X-Signature"), raw):
        await hub.audit.write(None, "webhook", "security.invalid_signature", "agent")
        raise ApiError(401, "invalid_signature", "invalid signature")
    try:
        event = AgentEvent.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        raise ApiError(422, "validation_error", "invalid agent event")
    if await hub.inbox.seen("agent", event.event_id):
        return {"accepted": True}
    env = Envelope(event_id=event.event_id, type=event.type, ts=event.ts, data=event.payload)
    await _route(hub, "agent", env, event.payload, session_id=event.session_id, run_id=event.run_id)
    return {"accepted": True}


@router.post("/webhooks/jobs/{server}")
async def job_callback_relay(request: Request, server: str):
    """Inbound edge for job-server status callbacks (docs/12 §7.6).

    agent_core is intranet-only and unreachable from external job servers, so
    webhook-mode servers push their terminal statuses here. The relay verifies
    the per-server X-Webhook-Secret against the hub-side copy
    (JOBS_WEBHOOK_SECRETS_JSON, rotatable independently of agent_core's own
    registry secret) and forwards the request verbatim to agent_core's intranet
    endpoint, which re-validates and applies the callback idempotently.

    Dumb pipe by design: body, secret header, and agent_core's response
    semantics (200/400/401/404/409) pass through untouched; no parsing, no
    dedup — idempotency stays with agent_core.
    """
    hub = request.app.state.hub
    secret = hub.s.jobs_webhook_secrets.get(server)
    if secret is None:
        raise ApiError(404, "not_found", f"no job callback relay configured for server {server!r}")
    sent = request.headers.get("X-Webhook-Secret", "")
    if not hmac.compare_digest(sent, secret):
        await hub.audit.write(None, "webhook", "security.invalid_signature", f"jobs:{server}")
        raise ApiError(401, "invalid_signature", "invalid or missing X-Webhook-Secret")
    raw = await request.body()
    try:
        resp = await hub.agent_http.post(
            f"{hub.s.agent_api_url}/webhook/jobs/{server}",
            content=raw,
            headers={"Content-Type": request.headers.get("Content-Type", "application/json"),
                     "X-Webhook-Secret": sent},
        )
    except httpx.HTTPError as e:
        await hub.audit.write(None, "webhook", "job_callback.relay_failed", server, {"error": str(e)})
        raise ApiError(502, "agent_unavailable", f"agent_core unreachable: {e}")
    await hub.audit.write(None, "webhook", "job_callback.relayed", server, {"status": resp.status_code})
    return Response(content=resp.content, status_code=resp.status_code,
                    media_type=resp.headers.get("content-type", "application/json"))