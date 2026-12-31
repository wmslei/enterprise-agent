"""C3 ops API called by gateway-back: POST /messages, PUT /messages/{ref},
POST /conversations/purge (docs/13 §5.1). The binding endpoints moved to
gateway-back; front stays unaware of bindings entirely (docs/13 §4) —
an unbound user's first message is answered by back's bind guide.

Handlers read the hub from `request.app.state.hub`, which the lifespan sets."""

from fastapi import APIRouter, Request
from pydantic import BaseModel, StrictStr

from common import signing
from common.errors import ApiError
from common.models import SendMessageRequest, SendMessageResponse, UpdateMessageRequest


class PurgeRequest(BaseModel):
    channel: StrictStr
    channel_user_id: StrictStr


def create_api_router(settings) -> APIRouter:
    router = APIRouter()

    async def verify(request: Request) -> bytes:
        raw = await request.body()
        ts = request.headers.get("X-Timestamp", "")
        sig = request.headers.get("X-Signature", "")
        if not signing.verify(settings.k_back_to_front, ts, sig, raw):
            raise ApiError(401, "invalid_signature", "signature check failed")
        return raw

    @router.post("/messages", response_model=SendMessageResponse)
    async def send_message(request: Request):
        raw = await verify(request)
        req = SendMessageRequest.model_validate_json(raw)
        return await request.app.state.hub.router.send(req)

    @router.put("/messages/{message_ref}")
    async def update_message(message_ref: str, request: Request):
        raw = await verify(request)
        req = UpdateMessageRequest.model_validate_json(raw)
        return await request.app.state.hub.router.update(message_ref, req.seq, req.message)

    @router.post("/conversations/purge")
    async def purge_conversations(request: Request):
        raw = await verify(request)
        req = PurgeRequest.model_validate_json(raw)
        removed = await request.app.state.hub.conversations.purge(
            request.app.state.hub.conn, req.channel, req.channel_user_id)
        return {"removed": removed}

    return router