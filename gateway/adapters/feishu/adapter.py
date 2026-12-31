"""FeishuAdapter: Feishu (Lark) channel over the SDK long-connection mode.

Long-connection (docs/architecture.md §5): the SDK opens a WebSocket to
Feishu, so no public HTTPS endpoint is needed for development or production.
The ws client runs its own asyncio loop in a dedicated thread and invokes
event handlers synchronously; inbound work is therefore scheduled back onto
the gateway's main loop via `run_coroutine_threadsafe`.

Like every adapter, this module only converts "channel protocol <-> unified
messages"; identity mapping, binding guidance and channel selection stay in
the gateway hub (docs/02 §2.2).
"""

import asyncio
import json
import logging
import threading
from typing import Any, Optional

from common.models import ActionResult, ConfirmRequest, DeletedMessage, Message, TextMessage

from gateway.adapters.base import ChannelAction, ChannelInbound, ChannelTarget, SendResult

log = logging.getLogger("gateway.feishu")


def _ensure_ws_loop() -> None:
    """The SDK captures a module-level loop at import time (`asyncio.get_event_loop()`
    in lark_oapi.ws.client). When the gateway imports it, that is the already-running
    main loop and `ws.start()` fails with "this event loop is already running".
    Call this from the ws thread before `ws.start()` to swap in a private loop."""
    import lark_oapi.ws.client as _lark_ws

    if _lark_ws.loop is None or _lark_ws.loop.is_running():
        loop = asyncio.new_event_loop()
        _lark_ws.loop = loop
        asyncio.set_event_loop(loop)

STATUS_TEMPLATE = {
    "success": "green", "failed": "red", "expired": "grey", "cancelled": "grey",
}


# --- pure conversion helpers (unit-testable without network) ----------------

# Feishu text bodies carry "@_user_1"-style placeholders for mentions; the
# actual mention list maps each key to a user (or the bot).


def parse_inbound(message, sender, bot_open_id: str | None) -> Optional[ChannelInbound]:
    """im.message.receive_v1 event -> ChannelInbound, or None to ignore.

    `sender` is the event's sender (a sibling of `message` on the event data).
    Rules: only text messages; messages sent by apps/bots are ignored (loop
    guard); group chats are only handled when the bot is @-mentioned (any
    mention counts while `bot_open_id` is unknown), and mention placeholders
    are stripped from the text.
    """
    if message.message_type != "text":
        return None
    if sender is None or sender.sender_type != "user" or sender.sender_id is None:
        return None
    open_id = sender.sender_id.open_id
    if not open_id:
        return None

    try:
        text = json.loads(message.content or "{}").get("text", "")
    except (ValueError, AttributeError):
        return None

    scope = "group" if message.chat_type == "group" else "direct"
    mentions = message.mentions or []
    if scope == "group":
        bot_mentions = [m for m in mentions
                        if bot_open_id is None or (m.id is not None and m.id.open_id == bot_open_id)]
        if not bot_mentions:
            return None  # group message without an @bot mention
        for m in mentions:
            if m.key:
                text = text.replace(m.key, "")
        text = text.strip()
        if not text:
            return None

    return ChannelInbound(
        channel="feishu",
        channel_user_id=open_id,
        channel_message_id=message.message_id,
        conversation_ref=message.chat_id,
        scope=scope,
        text=text,
        metadata={"chat_type": message.chat_type},
    )


def parse_card_action(data) -> Optional[ChannelAction]:
    """p2.card.action.trigger event -> ChannelAction, or None when the click
    did not originate from one of our cards (no value payload)."""
    action = getattr(data, "action", None)
    operator = getattr(data, "operator", None)
    context = getattr(data, "context", None)
    if action is None or not isinstance(action.value, dict) or operator is None:
        return None
    value = action.value
    if value.get("channel") != "feishu":
        return None
    return ChannelAction(
        channel="feishu",
        channel_user_id=operator.open_id or "",
        action_token=value.get("action_token", ""),
        action_id=value.get("action_id", ""),
        message_ref=value.get("message_ref", ""),
        conversation_ref=getattr(context, "open_chat_id", None) or "",
        metadata={"open_message_id": getattr(context, "open_message_id", None)},
    )


def _receive(target: ChannelTarget) -> tuple[str, str]:
    """(receive_id_type, receive_id): chat_id for group conversations, else open_id."""
    ref = target.conversation_ref or ""
    if ref.startswith("oc_"):
        return "chat_id", ref
    return "open_id", target.channel_user_id


def build_confirm_card(req: ConfirmRequest, message_ref: str) -> dict:
    """ConfirmRequest -> Feishu interactive card (classic card JSON).

    Each button carries the action identity in `value`, which Feishu echoes
    back in the p2.card.action.trigger event; `message_ref` lets the callback
    be tied to the delivered message.
    """
    lines = [f"**{d.label}**：{d.value}" for d in req.details]
    elements: list[dict] = []
    if req.summary:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": req.summary}})
    if lines:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}})
    buttons = []
    for a in req.actions:
        style = {"primary": "primary", "danger": "danger"}.get(a.style, "default")
        buttons.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": a.label},
            "value": {
                "channel": "feishu",
                "action_id": a.id,
                "action_token": req.action_token,
                "message_ref": message_ref or "",
            },
            "type": style,
        })
    if buttons:
        elements.append({"tag": "action", "actions": buttons})
    return {
        # update_multi is required on BOTH the original and the patched card for
        # Feishu's message-card patch API to accept the update (classic cards
        # default to false, i.e. single-viewer card, which cannot be updated).
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": req.title},
            "template": "blue",
        },
        "elements": elements,
    }


def build_result_card(res: ActionResult) -> dict:
    """ActionResult -> card that replaces the confirm card after a click."""
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": "操作结果"},
            "template": STATUS_TEMPLATE.get(res.status, "grey"),
        },
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": res.text}}],
    }


# --- adapter ------------------------------------------------------------------


class FeishuAdapter:
    name = "feishu"
    supports_update = True

    def __init__(self, app_id: str, app_secret: str, *, tenant_id: str = "default",
                 client=None, ws_client=None):
        self.app_id = app_id
        self.app_secret = app_secret
        self.tenant_id = tenant_id  # docs/14 T1: this bot belongs to one tenant
        self._client = client  # lark_oapi.Client; injectable for tests
        self._ws_client = ws_client  # lark_oapi.ws.Client; injectable for tests
        self.hub = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

    def on_hub(self, hub) -> None:
        self.hub = hub
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None  # on_hub outside a loop: events won't dispatch (tests only)

    # --- lifecycle ----------------------------------------------------------------

    def _build_sdk(self):
        import lark_oapi as lark
        from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

        client = self._client or (
            lark.Client.builder().app_id(self.app_id).app_secret(self.app_secret).build()
        )
        handler = (
            EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._on_message_event)
            .register_p2_card_action_trigger(self._on_card_action)
            .build()
        )
        ws = self._ws_client or lark.ws.Client(
            self.app_id, self.app_secret, event_handler=handler, auto_reconnect=True
        )
        return client, ws

    async def start(self) -> None:
        """Open the long connection in a background thread (blocks until stopped)."""
        client, ws = self._build_sdk()
        self._client = client

        def _run():
            try:
                _ensure_ws_loop()
                ws.start()  # blocking; runs its own loop with auto-reconnect
            except Exception:
                log.exception("feishu long connection stopped")

        self._thread = threading.Thread(target=_run, name="feishu-ws", daemon=True)
        self._thread.start()
        log.info("feishu adapter started (long connection)")

    # --- event handlers (synchronous; run on the ws thread) -------------------------

    def _schedule(self, coro):
        if self._loop is None:
            log.warning("feishu event dropped: gateway loop unknown")
            return
        asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _on_message_event(self, data) -> None:
        try:
            ib = parse_inbound(data.event.message, data.event.sender, None)
            if ib is None:
                return
            self._schedule(self.hub.on_inbound(ib))
        except Exception:
            log.exception("feishu inbound handling failed")

    def _on_card_action(self, data):
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

        try:
            act = parse_card_action(data.event)
            if act is not None:
                self._schedule(self.hub.on_action(act))
        except Exception:
            log.exception("feishu card action handling failed")
        return P2CardActionTriggerResponse()

    # --- ChannelAdapter protocol ------------------------------------------------------

    async def _create(self, target: ChannelTarget, msg_type: str, content: str) -> SendResult:
        import lark_oapi as lark
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        receive_id_type, receive_id = _receive(target)
        req = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(receive_id)
                .msg_type(msg_type)
                .content(content)
                .build()
            )
            .build()
        )
        resp = await self._client.im.v1.message.acreate(req)
        if not resp.success():
            return SendResult(ok=False, error=f"feishu create failed: code={resp.code} msg={resp.msg}")
        return SendResult(ok=True, channel_message_id=resp.data.message_id)

    async def send(self, target: ChannelTarget, message: Message, *, message_ref=None) -> SendResult:
        if isinstance(message, TextMessage):
            return await self._create(target, "text", json.dumps({"text": message.text}, ensure_ascii=False))
        if isinstance(message, ConfirmRequest):
            card = build_confirm_card(message, message_ref or "")
            return await self._create(target, "interactive", json.dumps(card, ensure_ascii=False))
        if isinstance(message, ActionResult):
            # Fallback when no card exists to update: post the result as text.
            return await self._create(target, "text", json.dumps({"text": message.text}, ensure_ascii=False))
        if isinstance(message, DeletedMessage):
            # Nothing was delivered for this ref yet; nothing to recall.
            return SendResult(ok=True, channel_message_id=None)
        return SendResult(ok=False, error=f"unsupported message type: {message.type}")

    async def update(self, target: ChannelTarget, channel_message_id: str, message: Message) -> SendResult:
        import lark_oapi as lark
        from lark_oapi.api.im.v1 import DeleteMessageRequest, PatchMessageRequest, PatchMessageRequestBody

        if isinstance(message, DeletedMessage):
            req = DeleteMessageRequest.builder().message_id(channel_message_id).build()
            resp = await self._client.im.v1.message.adelete(req)
            if not resp.success():
                return SendResult(ok=False, error=f"feishu recall failed: code={resp.code} msg={resp.msg}")
            return SendResult(ok=True, channel_message_id=channel_message_id)
        if isinstance(message, ActionResult):
            card = build_result_card(message)
            req = (
                PatchMessageRequest.builder()
                .message_id(channel_message_id)
                .request_body(PatchMessageRequestBody.builder()
                              .content(json.dumps(card, ensure_ascii=False))
                              .build())
                .build()
            )
            resp = await self._client.im.v1.message.apatch(req)
            if not resp.success():
                return SendResult(ok=False, error=f"feishu patch failed: code={resp.code} msg={resp.msg}")
            return SendResult(ok=True, channel_message_id=channel_message_id)
        # Text update on a non-card message: Feishu cards are the only patchable
        # rich content; append a new text message instead.
        return await self.send(target, message)