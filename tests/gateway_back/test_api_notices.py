"""gateway_back /messages notice meta: rate limiting by (to, kind), force
bypass, and /notices/clear.

Panel-originated reauth/bind notices used to be rate-limited by the panel's
own notices table, so the same user could get duplicate prompts from both
services. gateway-back is now the single limiter (docs/13 §5.5): a notice
whose kind went out within notice_interval is suppressed with 200 +
queued=false instead of reaching the user.
"""

import json
from types import SimpleNamespace

import httpx
import pytest

from common import clock, signing
from gateway_back import db
from gateway_back.app import create_app
from gateway_back.config import Settings
from gateway_back.hub import Hub

pytestmark = pytest.mark.anyio


@pytest.fixture
async def env(tmp_path):
    settings = Settings(db_path=str(tmp_path / "back.db"), background=False)
    conn = await db.connect(settings.db_path)
    hub = Hub(settings, conn)
    app = create_app(settings, hub=hub)
    app.state.settings = settings
    app.state.hub = hub
    app.state.conn = conn
    async with db.tx(conn):
        await db.run(
            conn,
            "INSERT INTO channel_bindings(channel, channel_user_id, agent_user_id, display_name,"
            " priority, status, created_at) VALUES('simple_chat', 'cu_1', 'u_1', 'U', 1, 'active', ?)",
            (clock.now(),))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://back") as client:
        yield SimpleNamespace(settings=settings, client=client, conn=conn)
    await hub.stop()


async def _post(env, path, body):
    raw = json.dumps(body, ensure_ascii=False).encode()
    headers = signing.make_headers(env.settings.k_panel_to_back, raw)
    r = await env.client.post(path, content=raw, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def post_notice(env, kind, msg_id, force=False):
    return await _post(env, "/messages", {
        "msg_id": msg_id, "to": "u_1",
        "message": {"type": "text", "text": f"notice {kind}"},
        "notice": {"kind": kind, "force": force},
    })


async def outbox_ids(env):
    rows = await db.fetchall(env.conn, "SELECT msg_id FROM outbox ORDER BY seq")
    return [r["msg_id"] for r in rows]


async def test_notice_suppressed_within_interval(env):
    assert (await post_notice(env, "reauth", "m1"))["queued"] is True
    r2 = await post_notice(env, "reauth", "m2")
    assert r2 == {"queued": False, "suppressed": True, "kind": "reauth"}
    assert await outbox_ids(env) == ["m1"]


async def test_notice_kinds_are_independent(env):
    assert (await post_notice(env, "reauth", "m1"))["queued"] is True
    assert (await post_notice(env, "bind_required_oa", "m2"))["queued"] is True
    assert await outbox_ids(env) == ["m1", "m2"]


async def test_force_bypasses_and_refreshes(env):
    assert (await post_notice(env, "reauth", "m1", force=True))["queued"] is True
    # the forced send refreshed last_at: a plain notice in the same window
    # is suppressed and only the forced one reached the outbox
    r = await post_notice(env, "reauth", "m2")
    assert r["queued"] is False
    assert await outbox_ids(env) == ["m1"]


async def test_clear_allows_renotification(env):
    await post_notice(env, "reauth", "m1")
    assert (await post_notice(env, "reauth", "m2"))["queued"] is False
    cleared = await _post(env, "/notices/clear", {"agent_user_id": "u_1", "kind": "reauth"})
    assert cleared == {"cleared": True}
    assert (await post_notice(env, "reauth", "m3"))["queued"] is True
    assert await outbox_ids(env) == ["m1", "m3"]


async def test_notice_meta_not_leaked_to_outbox_payload(env):
    # front never sees the notice field: back consumes it at the API edge
    await post_notice(env, "reauth", "m1")
    row = await db.fetchone(env.conn, "SELECT payload_json FROM outbox WHERE msg_id='m1'")
    assert "notice" not in json.loads(row["payload_json"])


async def test_plain_message_unaffected(env):
    r = await _post(env, "/messages", {
        "msg_id": "m1", "to": "u_1",
        "message": {"type": "text", "text": "hello"},
    })
    assert r["queued"] is True
    r2 = await _post(env, "/messages", {
        "msg_id": "m2", "to": "u_1",
        "message": {"type": "text", "text": "hello again"},
    })
    assert r2["queued"] is True
    assert await outbox_ids(env) == ["m1", "m2"]