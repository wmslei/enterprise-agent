"""docs/14 T1: tenant passthrough in gateway-back.

The tenant is fixed when the bind state is minted (the adapter's static
config): it is stamped onto binding_states, agent_users and channel_bindings,
and an emp_no owned by another tenant is refused with 409 tenant_mismatch
(docs/14 §2/§5, user-level guard).
"""

from types import SimpleNamespace

import httpx
import pytest

from common import clock, signing
from common.errors import ApiError
from common.models import BindingDisplay
from gateway_back import bindings, db, inbound
from gateway_back.app import create_app
from gateway_back.config import Settings
from gateway_back.hub import Hub

pytestmark = pytest.mark.anyio


class FakeFront:
    """The binding flow only needs a sink for its notifications."""

    def __init__(self):
        self.sent = []

    async def send(self, payload):
        self.sent.append(payload)


class FakeAgent:
    def __init__(self):
        self.posts = []

    async def post_message(self, session_id, message):
        self.posts.append((session_id, message))
        return 202, {"run_id": "r1"}


@pytest.fixture
async def env(tmp_path):
    settings = Settings(db_path=str(tmp_path / "back.db"), background=False)
    conn = await db.connect(settings.db_path)
    hub = Hub(settings, conn)
    hub.front = FakeFront()
    app = create_app(settings, hub=hub)
    app.state.settings = settings
    app.state.hub = hub
    app.state.conn = conn
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://back") as client:
        yield SimpleNamespace(settings=settings, conn=conn, hub=hub, client=client)
    await hub.stop()


# --- the tenant is fixed at state-mint time ----------------------------------


async def test_guide_stamps_tenant_on_state(env):
    await env.hub.binding_flow.guide("simple_chat", "cu_g1", "conv_1", "acme")
    row = await db.fetchone(env.conn,
                            "SELECT tenant_id FROM binding_states WHERE channel_user_id='cu_g1'")
    assert row["tenant_id"] == "acme"


async def test_ensure_carries_state_tenant_into_user_and_binding(env):
    flow = env.hub.binding_flow
    state = await flow._state_for("simple_chat", "cu_e1", "acme")
    uid, _name = await flow.ensure(state, "E001", BindingDisplay(name="张三"))
    user = await db.fetchone(env.conn, "SELECT tenant_id FROM agent_users WHERE agent_user_id=?", (uid,))
    assert user["tenant_id"] == "acme"
    b = await db.fetchone(env.conn,
                          "SELECT tenant_id FROM channel_bindings WHERE agent_user_id=?", (uid,))
    assert b["tenant_id"] == "acme"


async def test_confirm_carries_state_tenant_into_binding(env):
    flow = env.hub.binding_flow
    state = await flow._state_for("feishu", "ou_c1", "beta")
    assert await flow.confirm(state, "u_known", BindingDisplay(name="李四"))
    b = await db.fetchone(env.conn,
                          "SELECT tenant_id FROM channel_bindings WHERE channel_user_id='ou_c1'")
    assert b["tenant_id"] == "beta"


# --- cross-tenant guard -------------------------------------------------------


async def test_cross_tenant_emp_no_is_rejected(env):
    uid = await bindings.find_or_create_by_emp_no(env.conn, "E100", "张三", "acme")
    flow = env.hub.binding_flow
    state = await flow._state_for("simple_chat", "cu_x1", "other")
    with pytest.raises(ApiError) as ei:
        await flow.ensure(state, "E100", BindingDisplay(name="张三"))
    assert ei.value.status == 409 and ei.value.code == "tenant_mismatch"
    assert await db.fetchone(env.conn, "SELECT 1 AS x FROM channel_bindings WHERE agent_user_id=?",
                             (uid,)) is None


async def test_same_tenant_emp_no_reuses_user(env):
    # identity merge happens at the user level; a single active binding per
    # agent_user is enforced separately by _bind (docs/13 §6)
    uid1 = await bindings.find_or_create_by_emp_no(env.conn, "E200", "王五", "acme")
    uid2 = await bindings.find_or_create_by_emp_no(env.conn, "E200", "王五", "acme")
    assert uid1 == uid2


async def test_confirm_cross_tenant_holder_is_rejected(env):
    """Case b: the panel's global identity lookup may hand back a user owned by
    another tenant; the same 409 tenant_mismatch guard as case a applies
    (docs/14 §2/§5)."""
    uid = await bindings.find_or_create_by_emp_no(env.conn, "E300", "张三", "acme")
    flow = env.hub.binding_flow
    state = await flow._state_for("feishu", "ou_c2", "beta")
    with pytest.raises(ApiError) as ei:
        await flow.confirm(state, uid, BindingDisplay(name="张三"))
    assert ei.value.status == 409 and ei.value.code == "tenant_mismatch"
    assert await db.fetchone(env.conn, "SELECT 1 AS x FROM channel_bindings WHERE agent_user_id=?",
                             (uid,)) is None
    # same tenant: confirm succeeds
    uid2 = await bindings.find_or_create_by_emp_no(env.conn, "E301", "李四", "beta")
    state2 = await flow._state_for("feishu", "ou_c3", "beta")
    assert await flow.confirm(state2, uid2, BindingDisplay(name="李四"))


# --- inbound routing carries the tenant to the agent --------------------------


async def test_on_inbound_passes_tenant_to_agent(env):
    async with db.tx(env.conn):
        await db.run(
            env.conn,
            "INSERT INTO agent_users(agent_user_id,display_name,status,created_at,emp_no,tenant_id) "
            "VALUES('u_r1','U','active',?,'',?)",
            (clock.now(), "acme"))
        await db.run(
            env.conn,
            "INSERT INTO channel_bindings(channel, channel_user_id, agent_user_id, display_name,"
            " priority, status, created_at) VALUES('simple_chat','cu_r1','u_r1','U',1,'active',?)",
            (clock.now(),))
    env.hub.agent = FakeAgent()
    await inbound.on_inbound(env.hub, None, {
        "channel": "simple_chat", "channel_user_id": "cu_r1", "conversation_id": "c1",
        "message_id": "m1", "text": "你好", "idempotency_key": "k1",
        "tenant_id": "acme", "metadata": {}})
    _sid, message = env.hub.agent.posts[0]
    assert message.tenant_id == "acme"


async def test_quota_gate_uses_authoritative_tenant_not_payload(env):
    """docs/14 §5: the event payload claims a quota-free tenant while the
    user's stored row belongs to an over-quota one — the gate must still block
    (and the run's passthrough must carry the authoritative tenant too)."""
    env.settings.tenant_daily_token_quotas = {"acme": 10}
    async with db.tx(env.conn):
        await db.run(
            env.conn,
            "INSERT INTO agent_users(agent_user_id,display_name,status,created_at,emp_no,tenant_id) "
            "VALUES('u_q1','Q','active',?,'','acme')",
            (clock.now(),))
        await db.run(
            env.conn,
            "INSERT INTO channel_bindings(channel, channel_user_id, agent_user_id, display_name,"
            " priority, status, created_at) VALUES('simple_chat','cu_q1','u_q1','Q',1,'active',?)",
            (clock.now(),))
    await env.hub.usage.record("e_q1", "u_q1", "", "", {"input_tokens": 50})
    env.hub.agent = FakeAgent()
    await inbound.on_inbound(env.hub, None, {
        "channel": "simple_chat", "channel_user_id": "cu_q1", "conversation_id": "c_q1",
        "message_id": "m_q1", "text": "你好", "idempotency_key": "k_q1",
        "tenant_id": "beta", "metadata": {}})
    assert env.hub.agent.posts == []  # blocked by acme's quota despite the payload saying beta


# --- webhook: unbound identity is guided with the tenant from the event --------


async def test_webhook_front_unbound_guides_with_event_tenant(env):
    env.hub.agent = FakeAgent()
    body = {
        "event_id": "ev_t1", "type": "inbound.message", "ts": clock.now_iso(),
        "data": {
            "channel": "simple_chat", "channel_user_id": "cu_w1", "conversation_id": "c_w1",
            "conversation_ref": {}, "text": "你好", "message_id": "m_w1",
            "idempotency_key": "k_w1", "tenant_id": "acme", "metadata": {},
        },
    }
    import json
    raw = json.dumps(body, ensure_ascii=False).encode()
    headers = signing.make_headers(env.settings.k_front_to_back, raw)
    r = await env.client.post("/webhooks/front", content=raw, headers=headers)
    assert r.status_code == 200, r.text
    row = await db.fetchone(env.conn,
                            "SELECT tenant_id FROM binding_states WHERE channel_user_id='cu_w1'")
    assert row["tenant_id"] == "acme"