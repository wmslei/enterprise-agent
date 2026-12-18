import json

from fastapi import APIRouter, Request
from pydantic import ValidationError

from common import signing
from common.errors import ApiError
from common.models import CONNECTION_EVENTS, INTERNAL_EVENTS, Envelope

router = APIRouter()

APPROVAL_TARGET_TYPE = "approval_decision"


def _validate(model, data: dict) -> dict:
    try:
        return model.model_validate(data).model_dump(mode="json")
    except ValidationError as e:
        raise ApiError(422, "validation_error", "invalid event data",
                       {"errors": [{"loc": list(x["loc"]), "msg": x["msg"]} for x in e.errors()]})


async def _receive(request: Request, source: str, secret: str, registry: dict):
    core = request.app.state.core
    raw = await request.body()
    if not signing.verify(secret, request.headers.get("X-Timestamp"), request.headers.get("X-Signature"), raw):
        await core.audit.write(None, "webhook", "security.invalid_signature", source)
        raise ApiError(401, "invalid_signature", "invalid signature")
    try:
        env = Envelope.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        raise ApiError(422, "validation_error", "invalid envelope")
    model = registry.get(env.type)
    if model is None:
        raise ApiError(422, "unknown_event_type", f"unknown event type for this endpoint: {env.type}")
    if await core.inbox.seen(source, env.event_id):
        return {"accepted": True}
    data = _validate(model, env.data)
    await _route(core, source, env, data)
    return {"accepted": True}


async def _route(core, source: str, env: Envelope, data: dict) -> None:
    async def put(uid, status="pending"):
        await core.inbox.enqueue(source, env.event_id, env.type, uid, data, status)

    if source == "connection":
        uid = data["agent_user_id"]
        if await core.identity.get(uid) is None:
            await core.audit.write(None, "webhook", "security.unknown_agent_user", env.type)
            await put(None, "ignored")
        else:
            await put(uid)
        return

    # internal events carry internal uids; map them to agent users (map B)
    if env.type == "approval.changed":
        rows = await core.pending.pending_for_target(APPROVAL_TARGET_TYPE, data["approval_id"])
        uids = {r["agent_user_id"] for r in rows}
        applicant = await core.identity.by_external_uid(data["applicant_uid"])
        if applicant:
            uids.add(applicant)  # notify the applicant of the outcome, not just the card holder
        uids = sorted(uids)
    else:
        key = "approver_uid" if env.type == "approval.created" else "uid"
        mapped = await core.identity.by_external_uid(data[key])
        uids = [mapped] if mapped else []
    if not uids:
        await core.audit.write(None, "webhook", "internal_event.ignored", env.type, {"reason": "no_mapping"})
        await put(None, "ignored")
        return
    for u in uids:
        await put(u)


@router.post("/webhooks/connection", status_code=202)
async def connection_webhook(request: Request):
    core = request.app.state.core
    return await _receive(request, "connection", core.s.k_conn_to_core, CONNECTION_EVENTS)


@router.post("/webhooks/internal", status_code=202)
async def internal_webhook(request: Request):
    core = request.app.state.core
    return await _receive(request, "internal", core.s.k_internal_to_core, INTERNAL_EVENTS)
