import re
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from control_plane import db
from tests.mock_internal.conftest import authorize_code

pytestmark = pytest.mark.anyio


async def test_bind_succeeds_and_tokens_encrypted(env):
    r = await env.bind("zhangsan")
    assert r.status_code == 200, r.text
    uid = env.users["zhangsan"]
    assert uid.startswith("u_") and "zhangsan" not in uid
    assert await env.hub.vault.status(uid, "oa") == "active"
    assert env.conn.ensure_calls[0]["state"] == "bs_zhangsan"
    assert env.conn.ensure_calls[0]["display"]["name"] == "张三"
    row = await db.fetchone(env.hub.conn, "SELECT * FROM vault_tokens WHERE agent_user_id=?", (uid,))
    assert b"." not in bytes(row["access_token_enc"])[:5]  # Fernet token, not a JWT/plain value
    dump = b"".join(bytes(x) for x in (row["access_token_enc"], row["refresh_token_enc"]))
    plain = (await env.hub.vault.get_access_token(uid, "oa")).encode()
    assert plain not in dump


async def test_missing_nonce_rejected_without_token_exchange(env, hub_client):
    r = await hub_client.get("/oauth/bind", params={"state": "bs_x"})
    state = re.search(r"state=([^&]+)", r.headers["location"]).group(1)
    other = httpx.AsyncClient(transport=httpx.ASGITransport(app=hub_client.app), base_url="http://hub")
    async with other:
        r = await other.get("/oauth/callback", params={"code": "whatever", "state": state})
    assert r.status_code == 400
    assert (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM vault_tokens"))["c"] == 0
    assert (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM identity_map_b"))["c"] == 0


async def test_disabled_internal_account_cannot_bind(env):
    # the account is disabled after the user authorized but before the callback completes
    r = await env.bind("zhangsan", between=lambda: env.mi_exec(
        "UPDATE users SET status='disabled' WHERE uid='zhangsan'"))
    assert r.status_code != 200
    assert (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM identity_map_b"))["c"] == 0
    assert (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM vault_tokens"))["c"] == 0
    assert env.conn.confirm_calls == [] and env.conn.ensure_calls == []


@pytest.mark.parametrize("status", [410, 409, 404])
async def test_ensure_rejected_cleans_up(env, status):
    env.conn.ensure_status = status
    r = await env.bind("zhangsan")
    assert r.status_code == 400
    assert (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM identity_map_b"))["c"] == 0
    assert (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM vault_tokens"))["c"] == 0
    # the token that was obtained must be revoked at the internal system
    n = (await db.fetchone(env.mi, "SELECT COUNT(*) c FROM tokens WHERE revoked_at IS NOT NULL"))["c"]
    assert n >= 1


async def test_ensure_timeout_is_unconfirmed_and_stores_nothing(env):
    """5xx from back -> 202 "结果未确认"; nothing is attached locally. The
    promote-on-first-message retry lives in gateway-back (docs/13 §6)."""
    env.conn.ensure_status = 503
    r = await env.bind("zhangsan")
    assert r.status_code == 202
    assert await env.hub.identity.by_external_uid("oa", "zhangsan") is None
    assert (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM vault_tokens"))["c"] == 0


async def test_second_bind_confirms_existing_user(env):
    """First bind ensures (back creates by emp_no); a second bind for the same
    account finds the local mapping and confirms back's state instead."""
    await env.bind("zhangsan", state="bs_a")
    first = env.users["zhangsan"]
    r = await env.bind("zhangsan", state="bs_b")
    assert r.status_code == 200
    assert env.users["zhangsan"] == first
    assert len(env.conn.ensure_calls) == 1 and len(env.conn.confirm_calls) == 1
    assert env.conn.confirm_calls[0]["agent_user_id"] == first
    assert (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM identity_map_b"))["c"] == 1


async def _browser(env) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=env.client.app), base_url="http://hub")


async def test_notify_reauth_sends_notice_meta(env):
    """Rate limiting lives in gateway-back now (docs/13 §5.5): the panel sends
    the notice with meta; force is forwarded for back to honor."""
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    await env.hub.notify_reauth(uid, "oa")
    await env.settle()
    payload = env.conn.to(uid)[-1]["payload"]
    assert payload["notice"] == {"kind": "reauth", "force": False}
    await env.hub.notify_reauth(uid, "oa", force=True)
    await env.settle()
    assert env.conn.to(uid)[-1]["payload"]["notice"]["force"] is True


async def test_reauth_requires_same_account(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    await env.hub.notify_reauth(uid, "oa", force=True)
    await env.settle()
    link = re.search(r"ticket=([\w-]+)", env.conn.texts(uid)[-1]).group(1)

    async with await _browser(env) as browser:
        r = await browser.get("/oauth/reauth", params={"ticket": link})
        assert r.status_code == 302
        q = parse_qs(urlparse(r.headers["location"]).query)
        _, code = await authorize_code(env.mock_app, env.mock_settings, "wangwu",
                                       state=q["state"][0])  # wrong account
        r = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
        assert r.status_code == 400
        # ticket is single use
        r = await browser.get("/oauth/reauth", params={"ticket": link})
        assert r.status_code == 400


async def test_reauth_with_right_account_restores_access(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    await env.hub.vault.revoke_local(uid, "oa", "test")
    await env.hub.notify_reauth(uid, "oa", force=True)
    await env.settle()
    ticket = re.search(r"ticket=([\w-]+)", env.conn.texts(uid)[-1]).group(1)

    async with await _browser(env) as browser:
        r = await browser.get("/oauth/reauth", params={"ticket": ticket})
        q = parse_qs(urlparse(r.headers["location"]).query)
        _, code = await authorize_code(env.mock_app, env.mock_settings, "zhangsan", state=q["state"][0])
        r = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
    assert r.status_code == 200
    assert await env.hub.vault.status(uid, "oa") == "active"
    # reauth neither confirms nor ensures: only the initial bind hit back's binding API
    assert len(env.conn.ensure_calls) == 1 and env.conn.confirm_calls == []


async def test_token_replay_of_callback_rejected(env):
    async with await _browser(env) as browser:
        r = await browser.get("/oauth/bind", params={"state": "bs_1"})
        q = parse_qs(urlparse(r.headers["location"]).query)
        _, code = await authorize_code(env.mock_app, env.mock_settings, "zhangsan", state=q["state"][0])
        ok = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
        again = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
    assert ok.status_code == 200 and again.status_code == 400