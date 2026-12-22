"""C3 ops API called by the control plane: POST /messages, PUT /messages/{ref},
POST /bindings/confirm, POST /bindings/unbind (contracts §5, docs/02 §11).

Handlers read the hub from `request.app.state.hub`, which the lifespan sets."""

from fastapi import APIRouter, Request

from common import signing
from common.errors import ApiError
from common.models import (BindingConfirmRequest, SendMessageRequest,
                           SendMessageResponse, UnbindRequest, UpdateMessageRequest)


def create_api_router(settings) -> APIRouter:
    router = APIRouter()

    async def verify(request: Request) -> bytes:
        raw = await request.body()
        ts = request.headers.get("X-Timestamp", "")
        sig = request.headers.get("X-Signature", "")
        if not signing.verify(settings.k_hub_to_gateway, ts, sig, raw):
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

    @router.post("/bindings/confirm")
    async def confirm_binding(request: Request):
        raw = await verify(request)
        req = BindingConfirmRequest.model_validate_json(raw)
        await request.app.state.hub.binding_flow.confirm(req.state, req.agent_user_id, req.display.name,
                                                         system=req.system)
        return {"bound": True}

    @router.post("/bindings/unbind")
    async def unbind(request: Request):
        raw = await verify(request)
        req = UnbindRequest.model_validate_json(raw)
        remaining = await request.app.state.hub.binding_flow.unbind(req.agent_user_id, req.channel, req.reason)
        return {"remaining_bindings": remaining}

    return router