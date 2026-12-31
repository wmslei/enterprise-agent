"""Feishu adapter: pure conversion helpers + send/update against a fake SDK client."""

import json
from types import SimpleNamespace

import pytest

from common.models import ActionResult, ConfirmRequest, Detail, ActionButton
from gateway.adapters.feishu.adapter import (
    FeishuAdapter, _ensure_ws_loop, build_confirm_card, build_result_card,
    parse_card_action, parse_inbound,
)
from gateway.adapters.base import ChannelTarget

pytestmark = pytest.mark.anyio


# --- fakes -------------------------------------------------------------------


def _msg(message_id="om_1", chat_id="oc_1", chat_type="p2p", message_type="text",
         content='{"text":"你好"}', mentions=None):
    return SimpleNamespace(
        message_id=message_id, chat_id=chat_id, chat_type=chat_type, message_type=message_type,
        content=content, mentions=mentions,
    )


def _sender(sender_type="user", open_id="ou_1"):
    return SimpleNamespace(sender_type=sender_type,
                           sender_id=SimpleNamespace(open_id=open_id))


def _mention(key="@_user_1", open_id="ou_bot"):
    return SimpleNamespace(key=key, id=SimpleNamespace(open_id=open_id), name="bot")


class _Resp:
    def __init__(self, ok=True, code=0, msg="ok", message_id="om_out_1"):
        self._ok, self.code, self.msg = ok, code, msg
        self.data = SimpleNamespace(message_id=message_id)

    def success(self):
        return self._ok


class FakeImMessage:
    def __init__(self):
        self.created = []
        self.patched = []
        self.deleted = []
        self.fail = False

    async def acreate(self, req):
        self.created.append(req)
        return _Resp(ok=not self.fail, code=0 if not self.fail else 230002, msg="boom" if self.fail else "ok")

    async def apatch(self, req):
        self.patched.append(req)
        return _Resp(ok=not self.fail)

    async def adelete(self, req):
        self.deleted.append(req)
        return _Resp(ok=not self.fail)


def _adapter():
    im = FakeImMessage()
    client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=im)))
    return FeishuAdapter("cli_test", "secret", client=client), im


# --- parse_inbound -----------------------------------------------------------


async def test_parse_direct_text():
    ib = parse_inbound(_msg(content='{"text":"查一下年假"}'), _sender(), None)
    assert ib is not None
    assert ib.channel == "feishu"
    assert ib.channel_user_id == "ou_1"
    assert ib.channel_message_id == "om_1"
    assert ib.conversation_ref == "oc_1"
    assert ib.scope == "direct"
    assert ib.text == "查一下年假"


async def test_parse_ignores_non_text_and_app_senders():
    assert parse_inbound(_msg(message_type="image"), _sender(), None) is None
    assert parse_inbound(_msg(), _sender(sender_type="app"), None) is None


async def test_group_requires_bot_mention_and_strips_it():
    # no mention -> ignored
    assert parse_inbound(_msg(chat_type="group", content='{"text":"大家看下"}'), _sender(), None) is None
    # with mention -> text stripped
    ib = parse_inbound(
        _msg(chat_type="group", content='{"text":" @_user_1 查一下年假"}',
             mentions=[_mention()]), _sender(), None)
    assert ib is not None and ib.scope == "group"
    assert ib.text == "查一下年假"
    # mention of someone else only, while bot open_id is known -> ignored
    assert parse_inbound(
        _msg(chat_type="group", content='{"text":" @_user_1 帮忙"}',
             mentions=[_mention(open_id="ou_other")]), _sender(), "ou_bot") is None
    # matching bot -> handled
    ib = parse_inbound(
        _msg(chat_type="group", content='{"text":" @_user_1 帮忙"}',
             mentions=[_mention(open_id="ou_bot")]), _sender(), "ou_bot")
    assert ib is not None and ib.text == "帮忙"


# --- parse_card_action ---------------------------------------------------------


def _card_event(value=None, open_id="ou_clicker", chat_id="oc_1", message_id="om_card"):
    return SimpleNamespace(event=SimpleNamespace(
        action=SimpleNamespace(value=value),
        operator=SimpleNamespace(open_id=open_id),
        context=SimpleNamespace(open_chat_id=chat_id, open_message_id=message_id),
    ))


async def test_parse_card_action_roundtrip():
    value = {"channel": "feishu", "action_id": "approve", "action_token": "tok_1",
             "message_ref": "mr_1"}
    act = parse_card_action(_card_event(value).event)
    assert act is not None
    assert act.channel_user_id == "ou_clicker"
    assert act.action_id == "approve"
    assert act.action_token == "tok_1"
    assert act.message_ref == "mr_1"
    assert act.conversation_ref == "oc_1"


async def test_parse_card_action_ignores_foreign_cards():
    assert parse_card_action(_card_event(None).event) is None
    assert parse_card_action(_card_event({"channel": "other"}).event) is None


# --- card building ---------------------------------------------------------------


async def test_build_confirm_card_embeds_action_identity():
    req = ConfirmRequest(action_token="tok_1", title="审批确认", summary="请假单 ap_1",
                         details=[Detail(label="类型", value="年假")],
                         actions=[ActionButton(id="approve", label="同意", style="primary"),
                                  ActionButton(id="reject", label="拒绝", style="danger")])
    card = build_confirm_card(req, "mr_1")
    assert card["header"]["title"]["content"] == "审批确认"
    action_el = card["elements"][-1]
    b0, b1 = action_el["actions"]
    assert b0["type"] == "primary" and b1["type"] == "danger"
    assert b0["value"] == {"channel": "feishu", "action_id": "approve",
                           "action_token": "tok_1", "message_ref": "mr_1"}
    # the echoed value parses back into a ChannelAction
    act = parse_card_action(_card_event(b0["value"]).event)
    assert act.action_id == "approve" and act.action_token == "tok_1"


async def test_build_result_card_status_template():
    assert build_result_card(ActionResult(status="success", text="已同意"))["header"]["template"] == "green"
    assert build_result_card(ActionResult(status="failed", text="x"))["header"]["template"] == "red"


# --- send / update against the fake client ------------------------------------------


async def test_send_text_and_confirm():
    adapter, im = _adapter()
    from common.models import TextMessage

    target = ChannelTarget(channel_user_id="ou_1")
    r1 = await adapter.send(target, TextMessage(type="text", text="你好"))
    assert r1.ok and r1.channel_message_id == "om_out_1"
    body = im.created[0].request_body
    assert body.msg_type == "text"
    assert json.loads(body.content) == {"text": "你好"}
    assert im.created[0].receive_id_type == "open_id"

    req = ConfirmRequest(action_token="t", title="t", actions=[ActionButton(id="a", label="A")])
    r2 = await adapter.send(target, req, message_ref="mr_1")
    assert r2.ok
    body = im.created[1].request_body
    assert body.msg_type == "interactive"
    assert json.loads(body.content)["elements"][-1]["actions"][0]["value"]["message_ref"] == "mr_1"
    # Feishu only allows patching cards that declare update_multi on both sides.
    assert json.loads(body.content)["config"]["update_multi"] is True


async def test_send_targets_chat_when_conversation_ref_is_group():
    adapter, im = _adapter()
    target = ChannelTarget(channel_user_id="ou_1", conversation_ref="oc_group1")
    from common.models import TextMessage
    await adapter.send(target, TextMessage(type="text", text="hi"))
    req = im.created[0]
    assert req.receive_id_type == "chat_id"
    assert req.request_body.receive_id == "oc_group1"


async def test_update_result_patches_card_and_deleted_recalls():
    adapter, im = _adapter()
    target = ChannelTarget(channel_user_id="ou_1")
    from common.models import DeletedMessage

    r = await adapter.update(target, "om_card", ActionResult(status="success", text="已同意"))
    assert r.ok
    patched = json.loads(im.patched[0].request_body.content)
    assert patched["header"]["template"] == "green"
    assert patched["config"]["update_multi"] is True

    r = await adapter.update(target, "om_card", DeletedMessage(type="deleted"))
    assert r.ok
    assert im.deleted[0].message_id == "om_card"


async def test_send_failure_surfaces_error():
    adapter, im = _adapter()
    im.fail = True
    from common.models import TextMessage
    r = await adapter.send(ChannelTarget(channel_user_id="ou_1"), TextMessage(type="text", text="x"))
    assert not r.ok and "230002" in r.error


# --- event dispatch & app wiring --------------------------------------------------


class FakeHub:
    def __init__(self):
        self.inbound = []
        self.actions = []

    async def on_inbound(self, ib):
        self.inbound.append(ib)

    async def on_action(self, act):
        self.actions.append(act)


async def test_on_message_event_schedules_hub_inbound():
    import asyncio

    adapter, _ = _adapter()
    hub = FakeHub()
    adapter.on_hub(hub)  # captures the running (test) loop
    adapter._on_message_event(SimpleNamespace(event=SimpleNamespace(message=_msg(), sender=_sender())))
    await asyncio.sleep(0.05)
    assert len(hub.inbound) == 1
    assert hub.inbound[0].channel == "feishu"
    assert hub.inbound[0].text == "你好"


async def test_on_card_action_schedules_hub_action():
    import asyncio

    adapter, _ = _adapter()
    hub = FakeHub()
    adapter.on_hub(hub)
    value = {"channel": "feishu", "action_id": "approve", "action_token": "tok_1", "message_ref": "mr_1"}
    resp = adapter._on_card_action(_card_event(value))
    assert resp is not None  # callback contract: always answer Feishu
    await asyncio.sleep(0.05)
    assert len(hub.actions) == 1
    assert hub.actions[0].action_id == "approve"


async def test_app_registers_feishu_only_when_configured(settings, hub, monkeypatch):
    from gateway.app import create_app

    app = create_app(settings, hub=hub)
    async with app.router.lifespan_context(app):
        assert app.state.feishu is None
        assert "feishu" not in hub.adapters

    settings.feishu_app_id = "cli_test"
    settings.feishu_app_secret = "s"
    started = []

    class FakeFeishu:
        name = "feishu"

        def __init__(self, app_id, app_secret, tenant_id="default"):
            self.app_id = app_id
            self.tenant_id = tenant_id

        def on_hub(self, h):
            pass

        async def start(self):
            started.append(True)

    monkeypatch.setattr("gateway.app.FeishuAdapter", FakeFeishu)
    app = create_app(settings, hub=hub)
    async with app.router.lifespan_context(app):
        assert app.state.feishu is not None
        assert "feishu" in hub.adapters
        assert started == [True]


def test_ensure_ws_loop_replaces_running_loop(monkeypatch):
    """SDK captures the running main loop at import; _ensure_ws_loop must swap in a
    private loop so ws.start() does not fail with 'this event loop is already running'."""
    import lark_oapi.ws.client as ws_client

    class _FakeRunning:
        def is_running(self):
            return True

    monkeypatch.setattr(ws_client, "loop", _FakeRunning())
    _ensure_ws_loop()
    assert ws_client.loop is not None
    assert not ws_client.loop.is_running()


def test_ensure_ws_loop_keeps_idle_loop(monkeypatch):
    import asyncio
    import lark_oapi.ws.client as ws_client

    idle = asyncio.new_event_loop()
    monkeypatch.setattr(ws_client, "loop", idle)
    try:
        _ensure_ws_loop()
        assert ws_client.loop is idle  # not running -> left alone
    finally:
        idle.close()
