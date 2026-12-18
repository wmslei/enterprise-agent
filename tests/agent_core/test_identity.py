import re

import httpx
import pytest

from agent_core import db

pytestmark = pytest.mark.anyio


async def test_bind_succeeds_and_tokens_encrypted(env):
    r = await env.bind("zhangsan")
    assert r.status_code == 200, r.text
    uid = env.users["zhangsan"]
    assert uid.startswith("u_") and "zhangsan" not in uid
    assert await env.core.vault.status(uid) == "active"
    assert env.conn.confirm_calls[0]["state"] == "bs_zhangsan"
    assert env.conn.confirm_calls[0]["display"]["name"] == "张三"
    row = await db.fetchone(env.core.conn, "SELECT * FROM vault_tokens WHERE agent_user_id=?", (uid,))
    assert b"." not in bytes(row["access_token_enc"])[:5]  # Fernet token, not a JWT/plain value
    dump = b"".join(bytes(x) for x in (row["access_token_enc"], row["refresh_token_enc"]))
    plain = (await env.core.vault.get_access_token(uid)).encode()
    assert plain not in dump


async def test_missing_nonce_rejected_without_token_exchange(env, core_client):
    r = await core_client.get("/oauth/bind", params={"state": "bs_x"})
    state = re.search(r"state=([^&]+)", r.headers["location"]).group(1)
    other = httpx.AsyncClient(transport=httpx.ASGITransport(app=core_client.app), base_url="http://core")
    async with other:
        r = await other.get("/oauth/callback", params={"code": "whatever", "state": state})
    assert r.status_code == 400
    assert (await db.fetchone(env.core.conn, "SELECT COUNT(*) c FROM vault_tokens"))["c"] == 0
    assert (await db.fetchone(env.core.conn, "SELECT COUNT(*) c FROM agent_users"))["c"] == 0


async def test_disabled_internal_account_cannot_bind(env):
    # the account is disabled after the user authorized but before the callback completes
    r = await env.bind("zhangsan", between=lambda: env.mi_exec("UPDATE users SET status='disabled' WHERE uid='zhangsan'"))
    assert r.status_code != 200
    assert (await db.fetchone(env.core.conn, "SELECT COUNT(*) c FROM agent_users"))["c"] == 0
    assert (await db.fetchone(env.core.conn, "SELECT COUNT(*) c FROM vault_tokens"))["c"] == 0
    assert env.conn.confirm_calls == []


@pytest.mark.parametrize("status", [410, 409, 404])
async def test_confirm_rejected_cleans_up(env, status):
    env.conn.confirm_status = status
    r = await env.bind("zhangsan")
    assert r.status_code == 400
    assert (await db.fetchone(env.core.conn, "SELECT COUNT(*) c FROM agent_users"))["c"] == 0
    assert (await db.fetchone(env.core.conn, "SELECT COUNT(*) c FROM vault_tokens"))["c"] == 0
    # the token that was obtained must be revoked at the internal system
    n = (await db.fetchone(env.mi, "SELECT COUNT(*) c FROM tokens WHERE revoked_at IS NOT NULL"))["c"]
    assert n >= 1


async def test_confirm_timeout_keeps_pending_then_first_message_promotes(env):
    env.conn.confirm_status = 503
    r = await env.bind("zhangsan")
    assert r.status_code == 202
    uid = await env.core.identity.by_external_uid("zhangsan")
    assert await env.core.vault.status(uid) == "pending_bind"
    env.users["zhangsan"] = uid
    await env.message("zhangsan", "你好")
    await env.settle()
    assert await env.core.vault.status(uid) == "active"


async def test_unconfirmed_pending_is_cleaned_after_ttl(env, advance):
    env.conn.confirm_status = 503
    await env.bind("zhangsan")
    uid = await env.core.identity.by_external_uid("zhangsan")
    advance(env.core.s.bind_pending_ttl + 1)
    await env.core.maintenance_once()
    assert await env.core.vault.status(uid) is None


async def test_second_channel_reuses_agent_user(env):
    await env.bind("zhangsan", state="bs_a")
    first = env.users["zhangsan"]
    r = await env.bind("zhangsan", state="bs_b")
    assert r.status_code == 200
    assert env.users["zhangsan"] == first
    assert (await db.fetchone(env.core.conn, "SELECT COUNT(*) c FROM agent_users"))["c"] == 1


async def test_reauth_requires_same_account(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    await env.core.notify_reauth(uid, force=True)
    await env.settle()
    link = re.search(r"ticket=([\w-]+)", env.conn.texts(uid)[-1]).group(1)

    from tests.mock_internal.conftest import authorize_code
    from urllib.parse import parse_qs, urlparse

    browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=env.client.app), base_url="http://core")
    async with browser:
        r = await browser.get("/oauth/reauth", params={"ticket": link})
        assert r.status_code == 302
        q = parse_qs(urlparse(r.headers["location"]).query)
        _, code = await authorize_code(env.mock_app, env.mock_settings, "wangwu", state=q["state"][0])  # wrong account
        r = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
        assert r.status_code == 400
        # ticket is single use
        r = await browser.get("/oauth/reauth", params={"ticket": link})
        assert r.status_code == 400


async def test_reauth_with_right_account_restores_access(env):
    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    await env.core.vault.revoke_local(uid, "test")
    await env.core.notify_reauth(uid, force=True)
    await env.settle()
    ticket = re.search(r"ticket=([\w-]+)", env.conn.texts(uid)[-1]).group(1)

    from tests.mock_internal.conftest import authorize_code
    from urllib.parse import parse_qs, urlparse

    browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=env.client.app), base_url="http://core")
    async with browser:
        r = await browser.get("/oauth/reauth", params={"ticket": ticket})
        q = parse_qs(urlparse(r.headers["location"]).query)
        _, code = await authorize_code(env.mock_app, env.mock_settings, "zhangsan", state=q["state"][0])
        r = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
    assert r.status_code == 200
    assert await env.core.vault.status(uid) == "active"
    assert len(env.conn.confirm_calls) == 1  # reauth does not involve the connection module


async def test_token_replay_of_callback_rejected(env):
    from urllib.parse import parse_qs, urlparse
    from tests.mock_internal.conftest import authorize_code

    browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=env.client.app), base_url="http://core")
    async with browser:
        r = await browser.get("/oauth/bind", params={"state": "bs_1"})
        q = parse_qs(urlparse(r.headers["location"]).query)
        _, code = await authorize_code(env.mock_app, env.mock_settings, "zhangsan", state=q["state"][0])
        ok = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
        again = await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})
    assert ok.status_code == 200 and again.status_code == 400
