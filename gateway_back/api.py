"""gateway_back HTTP surface (docs/13 §5):

- POST /webhooks/front      front -> back events (K_FRONT_TO_BACK)
- POST /webhooks/agent      agent -> back events (K_AGENT_TO_BACK)
- POST /messages            panel -> back (K_PANEL_TO_BACK), outbox enqueue, docs/13 §5.5
                            (request may carry notice meta: back rate-limits
                            by (to, kind) before enqueueing)
- POST /notices/clear       panel -> back (K_PANEL_TO_BACK), drop a notice
                            rate-limit record (failed OAuth flow re-notify)
- POST /bindings/confirm    panel -> back (K_PANEL_TO_BACK), docs/13 §6 case b
- POST /bindings/ensure     panel -> back (K_PANEL_TO_BACK), docs/13 §6 case a
- POST /lifecycle/status    panel -> back (K_PANEL_TO_BACK), docs/13 §5.5a
- GET  /identity/status     panel -> back (K_PANEL_TO_BACK), approvals checks
- GET  /bindings/status     front -> back (K_FRONT_TO_BACK), simple_chat bound flag
"""

import json
import logging

from fastapi import APIRouter, Request
from pydantic import ValidationError

from gateway_back import bindings, db
from gateway_back.binding_flow import ApiError
from gateway_back.inbound import mark_notice, should_notify
from common import signing
from common.errors import install_error_handlers  # noqa: F401  (registered in app.py)
from common.errors import ApiError as CommonApiError
from common.models import (AgentEvent, BindingConfirmRequest, BindingEnsureRequest,
                           BindingEnsureResponse, Envelope, FRONT_EVENTS,
                           LifecycleStatusRequest, SendMessageRequest)

log = logging.getLogger("gateway_back")


def create_api_router(settings) -> APIRouter:
    router = APIRouter()

    async def verify(request: Request, secret: str) -> bytes:
        raw = await request.body()
        ts = request.headers.get("X-Timestamp", "")
        sig = request.headers.get("X-Signature", "")
        if not signing.verify(secret, ts, sig, raw):
            raise CommonApiError(401, "invalid_signature", "signature check failed")
        return raw

    # --- webhooks ---------------------------------------------------------------

    @router.post("/webhooks/front")
    async def webhook_front(request: Request):
        hub = request.app.state.hub

        async def resolve_uid(data: dict):
            binding = await bindings.get_active(hub.conn, data["channel"], data["channel_user_id"])
            return binding["agent_user_id"] if binding else None

        raw = await verify(request, settings.k_front_to_back)
        env = Envelope.model_validate_json(raw)
        if env.type == "inbound.message":
            data = FRONT_EVENTS["inbound.message"].model_validate(env.data).model_dump(mode="json")
            if await hub.inbox.seen("front", env.event_id):
                return {"accepted": True}
            binding = await bindings.get_active(hub.conn, data["channel"], data["channel_user_id"])
            if binding is None:
                # unbound identity: guide inline (no agent_user_id to key an outbox row),
                # then mark the event seen so front's retry does not re-guide.
                await hub.binding_flow.guide(data["channel"], data["channel_user_id"],
                                             data["conversation_id"])
                await hub.inbox.enqueue("front", env.event_id, env.type, None, data, status="ignored")
            else:
                await hub.inbox.enqueue("front", env.event_id, env.type, binding["agent_user_id"], data)
            return {"accepted": True}
        if env.type == "action.invoked":
            data = FRONT_EVENTS["action.invoked"].model_validate(env.data).model_dump(mode="json")
            if await hub.inbox.seen("front", env.event_id):
                return {"accepted": True}
            binding = await bindings.get_active(hub.conn, data["channel"], data["channel_user_id"])
            if binding is None:
                await hub.inbox.enqueue("front", env.event_id, env.type, None, data, status="ignored")
                return {"accepted": True}
            uid = binding["agent_user_id"]
            if await bindings.user_status(hub.conn, uid) != "active":
                # gate moved forward (docs/13 §5.6): disabled users' actions are dropped
                await hub.inbox.enqueue("front", env.event_id, env.type, None, data, status="ignored")
                return {"accepted": True}
            await hub.inbox.enqueue("front", env.event_id, env.type, uid, data)
            return {"accepted": True}
        raise CommonApiError(422, "unknown_event", f"unhandled event type {env.type}")

    @router.post("/webhooks/agent", status_code=202)
    async def webhook_agent(request: Request):
        # The agent's emitter posts a bare AgentEvent body (no Envelope wrapper).
        hub = request.app.state.hub
        raw = await verify(request, settings.k_agent_to_back)
        ev = AgentEvent.model_validate_json(raw)
        if await hub.inbox.seen("agent", ev.event_id):
            return {"accepted": True}
        uid = await hub.sessions.by_session(ev.session_id)
        data = dict(ev.payload)
        if uid is None:
            await hub.inbox.enqueue("agent", ev.event_id, ev.type, None, data, status="ignored")
        else:
            await hub.inbox.enqueue("agent", ev.event_id, ev.type, uid, data,
                                    run_id=ev.run_id, session_id=ev.session_id)
        return {"accepted": True}

    # --- panel REST ----------------------------------------------------------------

    @router.post("/messages")
    async def send_message(request: Request):
        """panel -> back: queue a user-facing message/card (docs/13 §5.5).

        The panel supplies its own msg_id (cards are updated later by msg_id);
        re-posting the same msg_id is a no-op. Targets are resolved from the
        user's active bindings here, not by the caller.
        """
        await verify(request, settings.k_panel_to_back)
        body = json.loads(await request.body())
        # docs/13 §5.2: the agent echoes context with the agent_user_id
        # pass-through key attached (the panel relays run context verbatim);
        # it is agent-internal routing metadata and not part of SendContext.
        ctx = body.get("context")
        if isinstance(ctx, dict):
            ctx.pop("agent_user_id", None)
            body["context"] = ctx or None
        try:
            req = SendMessageRequest.model_validate(body)
        except ValidationError as e:
            raise CommonApiError(422, "validation_error", "invalid send_message request",
                                 {"errors": str(e)[:500]})
        hub = request.app.state.hub
        rows = await bindings.list_active(hub.conn, req.to)
        if not rows:
            raise CommonApiError(404, "not_found", "no active binding", {"reason": "no_binding"})
        if req.notice and not req.notice.force:
            # rate-limited notice: suppress until notice_interval has passed
            # since the same kind last went out to this user
            if not await should_notify(hub, req.to, req.notice.kind):
                log.info("notice suppressed: user=%s kind=%s", req.to, req.notice.kind)
                return {"queued": False, "suppressed": True, "kind": req.notice.kind}
        msg_id = await hub.outbox.send(
            req.to, req.message.model_dump(mode="json"),
            req.context.model_dump(mode="json") if req.context else None,
            mode=req.delivery.mode, must_deliver=req.delivery.must_deliver,
            run_id=req.run_id, msg_id=req.msg_id)
        if req.notice and req.notice.force:
            # forced send still refreshes the rate-limit record so later
            # non-forced notices of the same kind are spaced out
            await mark_notice(hub, req.to, req.notice.kind)
        return {"queued": True, "msg_id": msg_id}

    @router.post("/notices/clear")
    async def clear_notice(request: Request):
        """panel -> back: drop a notice rate-limit record. Used when an OAuth
        flow ends in failure — the user has no link and must not be locked
        out of re-notices for notice_interval."""
        await verify(request, settings.k_panel_to_back)
        body = json.loads(await request.body())
        agent_user_id = body.get("agent_user_id")
        kind = body.get("kind")
        if not agent_user_id or not kind:
            raise CommonApiError(422, "validation_error", "agent_user_id and kind required", {})
        conn = request.app.state.hub.conn
        async with db.tx(conn):
            await db.run(conn, "DELETE FROM notices WHERE agent_user_id=? AND kind=?",
                         (agent_user_id, kind))
        return {"cleared": True}

    @router.post("/messages/update")
    async def update_message(request: Request):
        """Refresh a card/message by its original msg_id (docs/13 §5.5)."""
        await verify(request, settings.k_panel_to_back)
        body = json.loads(await request.body())
        hub = request.app.state.hub
        msg_id = await hub.outbox.update(body["agent_user_id"], body["msg_id"], body["message"])
        return {"queued": msg_id is not None, "msg_id": msg_id}

    @router.post("/bindings/confirm")
    async def confirm_binding(request: Request):
        await verify(request, settings.k_panel_to_back)
        req = BindingConfirmRequest.model_validate_json(await request.body())
        await request.app.state.hub.binding_flow.confirm(
            req.state, req.agent_user_id, req.display, system=req.system)
        return {"bound": True}

    @router.post("/bindings/ensure")
    async def ensure_binding(request: Request):
        await verify(request, settings.k_panel_to_back)
        req = BindingEnsureRequest.model_validate_json(await request.body())
        agent_user_id, display_name = await request.app.state.hub.binding_flow.ensure(
            req.state, req.emp_no, req.display, system=req.system)
        return BindingEnsureResponse(agent_user_id=agent_user_id,
                                     display_name=display_name).model_dump(mode="json")

    @router.post("/lifecycle/status")
    async def lifecycle_status(request: Request):
        await verify(request, settings.k_panel_to_back)
        req = LifecycleStatusRequest.model_validate_json(await request.body())
        hub = request.app.state.hub
        await bindings.set_status(hub.conn, req.agent_user_id, req.status, req.reason)
        if req.status == "disabled":
            # stop in-flight work and delete history (compliance, docs/13 §5.5a)
            await hub.inbox.ignore_pending(req.agent_user_id, ("inbound.", "action."))
            for r in await bindings.list_active(hub.conn, req.agent_user_id):
                try:
                    await hub.front.purge_conversations(r["channel"], r["channel_user_id"])
                except Exception:
                    log.warning("purge failed for %s/%s", r["channel"], r["channel_user_id"])
            await hub.sessions.delete(req.agent_user_id)
        return {"ok": True}

    @router.get("/identity/status")
    async def identity_status(request: Request, agent_user_id: str):
        await verify(request, settings.k_panel_to_back)
        status = await bindings.user_status(request.app.state.hub.conn, agent_user_id)
        return {"agent_user_id": agent_user_id, "status": status}

    # --- front REST -----------------------------------------------------------------

    @router.get("/bindings/status")
    async def binding_status(request: Request, channel: str, channel_user_id: str):
        raw = await request.body()
        ts = request.headers.get("X-Timestamp", "")
        sig = request.headers.get("X-Signature", "")
        if not signing.verify(settings.k_front_to_back, ts, sig, raw):
            raise CommonApiError(401, "invalid_signature", "signature check failed")
        binding = await bindings.get_active(request.app.state.hub.conn, channel, channel_user_id)
        return {"bound": binding is not None}

    return router