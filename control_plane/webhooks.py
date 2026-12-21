"""Webhook endpoints (docs/08 §4): gateway / internal / agent event ingestion.

Each endpoint verifies its own per-direction HMAC secret, validates the envelope,
dedupes via the inbox, resolves the agent_user, then enqueues for serial consumption.
"""

import json

from fastapi import APIRouter, Request
from pydantic import ValidationError

from common import signing
from common.errors import ApiError
from common.models import (CONNECTION_EVENTS, INTERNAL_EVENTS, AgentEvent, Envelope)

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

    # internal events carry internal uids; map them to agent users (map B)
    if env.type == "approval.changed":
        rows = await hub.pending.pending_for_target(APPROVAL_TARGET_TYPE, data["approval_id"])
        uids = {r["agent_user_id"] for r in rows}
        applicant = await hub.identity.by_external_uid(data["applicant_uid"])
        if applicant:
            uids.add(applicant)  # notify the applicant of the outcome, not just the card holder
        uids = sorted(uids)
    else:
        key = "approver_uid" if env.type == "approval.created" else "uid"
        mapped = await hub.identity.by_external_uid(data[key])
        uids = [mapped] if mapped else []
    if not uids:
        await hub.audit.write(None, "webhook", "internal_event.ignored", env.type, {"reason": "no_mapping"})
        await put(None, "ignored")
        return
    for u in uids:
        await put(u)


@router.post("/webhooks/gateway", status_code=202)
async def gateway_webhook(request: Request):
    hub = request.app.state.hub
    return await _receive(request, "gateway", hub.s.k_gateway_to_hub, CONNECTION_EVENTS)


@router.post("/webhooks/internal", status_code=202)
async def internal_webhook(request: Request):
    hub = request.app.state.hub
    return await _receive(request, "internal", hub.s.k_internal_to_hub, INTERNAL_EVENTS)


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