import aiosqlite
import httpx
import pytest

from mock_internal import db, users
from mock_internal.config import SYSTEM_CLIENT_IDS, SYSTEM_CLIENT_SECRETS
from tests.mock_internal.conftest import authorize_code, exchange

import re
import html
from urllib.parse import parse_qs, urlparse

pytestmark = pytest.mark.anyio


async def test_logout_from_consent_switches_user_and_returns_to_authorize(app, settings):
    """Consent-page logout keeps the authorize URL so re-login resumes the flow."""
    from mock_internal.seed import PASSWORD

    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mi")
    params = {"client_id": SYSTEM_CLIENT_IDS["oa"], "redirect_uri": settings.oauth_redirect_uri,
              "state": "sw1", "response_type": "code"}
    r = await c.get("/oa/oauth/authorize", params=params)
    assert r.status_code == 303
    nxt = parse_qs(urlparse(r.headers["location"]).query)["next"][0]
    r = await c.post("/oa/login", data={"username": "zhangsan", "password": PASSWORD, "next": nxt})
    assert r.status_code == 303

    r = await c.get("/oa/oauth/authorize", params=params)
    assert r.status_code == 200 and "退出（切换用户）" in r.text
    # the logout form carries the original authorize URL as `next`
    m = re.search(r'name="next" value="([^"]+)"', r.text)
    assert m and parse_qs(urlparse(html.unescape(m.group(1))).query)["client_id"] == [SYSTEM_CLIENT_IDS["oa"]]
    r = await c.post("/oa/logout", data={"next": html.unescape(m.group(1))})  # browser decodes &amp;
    assert r.status_code == 303
    after = parse_qs(urlparse(r.headers["location"]).query)["next"][0]
    assert after == nxt

    # logging in as a different user lands back on the consent page, as that user
    r = await c.post("/oa/login", data={"username": "wangwu", "password": PASSWORD, "next": after})
    assert r.status_code == 303
    r = await c.get(r.headers["location"])
    assert r.status_code == 200 and "王五" in r.text


async def test_full_flow_and_me(client, auth):
    r = await client.get("/oa/api/me", headers=await auth("zhangsan"))
    assert r.status_code == 200
    body = r.json()
    assert body["uid"] == "zhangsan" and body["department"] == "采购部" and body["status"] == "active"


async def test_no_token_or_garbage_token_is_401(client):
    assert (await client.get("/oa/api/me")).status_code == 401
    assert (await client.get("/oa/api/me", headers={"Authorization": "Bearer nope"})).status_code == 401


async def test_redirect_uri_mismatch_shows_error_without_redirect(client, settings):
    r = await client.get(
        "/oa/oauth/authorize",
        params={"client_id": SYSTEM_CLIENT_IDS["oa"], "redirect_uri": "http://evil.example/cb",
                "response_type": "code", "state": "x"},
    )
    assert r.status_code == 400 and "location" not in r.headers


async def test_prefix_redirect_uri_is_rejected(client, settings):
    r = await client.get(
        "/oa/oauth/authorize",
        params={"client_id": SYSTEM_CLIENT_IDS["oa"], "redirect_uri": settings.oauth_redirect_uri + "/x",
                "response_type": "code"},
    )
    assert r.status_code == 400


async def test_code_expires_after_60s(app, client, settings, advance):
    _, code = await authorize_code(app, settings, "zhangsan")
    advance(61)
    assert (await exchange(client, settings, code)).status_code == 400


async def test_code_reuse_revokes_issued_tokens(app, client, settings):
    _, code = await authorize_code(app, settings, "zhangsan")
    first = (await exchange(client, settings, code)).json()
    assert (await client.get("/oa/api/me", headers={"Authorization": f"Bearer {first['access_token']}"})).status_code == 200
    assert (await exchange(client, settings, code)).status_code == 400
    assert (await client.get("/oa/api/me", headers={"Authorization": f"Bearer {first['access_token']}"})).status_code == 401


async def test_code_bound_to_redirect_uri_and_client_secret(app, client, settings):
    _, code = await authorize_code(app, settings, "zhangsan")
    assert (await exchange(client, settings, code, redirect_uri="http://other/cb")).status_code == 400
    r = await client.post("/oa/oauth/token", data={"grant_type": "authorization_code", "code": code,
                    "redirect_uri": settings.oauth_redirect_uri, "client_id": SYSTEM_CLIENT_IDS["oa"],
                    "client_secret": "wrong"})
    assert r.status_code == 401


async def test_refresh_rotation_and_reuse_revokes_chain(client, settings, tokens_for):
    t1 = await tokens_for("zhangsan")

    async def refresh(tok):
        return await client.post("/oa/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok,
                           "client_id": SYSTEM_CLIENT_IDS["oa"], "client_secret": SYSTEM_CLIENT_SECRETS["oa"]})

    r = await refresh(t1["refresh_token"])
    assert r.status_code == 200
    t2 = r.json()
    assert (await client.get("/oa/api/me", headers={"Authorization": f"Bearer {t2['access_token']}"})).status_code == 200
    assert (await refresh(t1["refresh_token"])).status_code == 400  # reuse of the rotated token
    assert (await client.get("/oa/api/me", headers={"Authorization": f"Bearer {t2['access_token']}"})).status_code == 401
    assert (await refresh(t2["refresh_token"])).status_code == 400


async def test_access_token_expires_and_revoke(client, settings, tokens_for, advance):
    t = await tokens_for("zhangsan")
    h = {"Authorization": f"Bearer {t['access_token']}"}
    assert (await client.get("/oa/api/me", headers=h)).status_code == 200
    advance(15 * 60 + 1)
    assert (await client.get("/oa/api/me", headers=h)).status_code == 401


async def test_revoke_endpoint(client, settings, tokens_for):
    t = await tokens_for("lisi")
    r = await client.post("/oa/oauth/revoke", data={"token": t["refresh_token"], "client_id": SYSTEM_CLIENT_IDS["oa"],
                    "client_secret": SYSTEM_CLIENT_SECRETS["oa"]})
    assert r.status_code == 200
    assert (await client.get("/oa/api/me", headers={"Authorization": f"Bearer {t['access_token']}"})).status_code == 401


async def test_disabled_user_cannot_login(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mi") as c:
        r = await c.post("/oa/login", data={"username": "qianqi", "password": "ChangeMe123!", "next": "/admin"})
    assert r.status_code == 401


async def test_disable_takes_effect_on_next_request_and_emits_event(client, conn, auth):
    h = await auth("zhangsan")
    assert (await client.get("/oa/api/me", headers=h)).status_code == 200
    await users.set_status(conn, "zhangsan", "disabled")
    assert (await client.get("/oa/api/me", headers=h)).status_code == 401
    ev = await db.fetchall(conn, "SELECT type,data_json FROM event_outbox")
    assert [(e["type"], e["data_json"]) for e in ev] == [("user.disabled", '{"uid": "zhangsan"}')]
    await users.set_status(conn, "zhangsan", "active")
    assert (await db.fetchone(conn, "SELECT type FROM event_outbox ORDER BY created_at DESC"))["type"] == "user.enabled"


async def test_scope_enforced(client, auth):
    h = await auth("zhangsan", scope="profile")
    assert (await client.get("/oa/api/me", headers=h)).status_code == 200
    assert (await client.get("/oa/api/approvals", headers=h)).status_code == 403
    assert (await client.post("/oa/api/docs/search", json={"query": "报销"}, headers=h)).status_code == 403


async def test_no_plaintext_secrets_in_db(settings, conn, tokens_for):
    t = await tokens_for("zhangsan")
    tables = await db.fetchall(
        conn, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    lines = []
    for name in tables:
        for r in await db.fetchall(conn, f'SELECT * FROM "{name["name"]}"'):
            lines.append(str(dict(r)))
    dump = "\n".join(lines)
    for secret in (t["access_token"], t["refresh_token"], "ChangeMe123!", SYSTEM_CLIENT_SECRETS["oa"]):
        assert secret not in dump
    assert isinstance(conn, aiosqlite.Connection)


async def test_consent_requires_csrf(app, settings):
    c, _ = await authorize_code(app, settings, "zhangsan")
    r = await c.post("/oa/oauth/authorize", data={"client_id": SYSTEM_CLIENT_IDS["oa"],
               "redirect_uri": settings.oauth_redirect_uri, "scope": "profile", "decision": "allow", "csrf": "bad"})
    assert r.status_code == 400
    await c.aclose()