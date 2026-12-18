import re
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from common import clock
from mock_internal import db
from mock_internal.app import create_app
from mock_internal.config import Settings
from mock_internal.seed import PASSWORD, seed


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def settings(tmp_path):
    s = Settings(db_path=str(tmp_path / "mi.db"), worker_enabled=False)
    await seed(s)
    return s


@pytest.fixture
async def app(settings):
    return create_app(settings)


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mi") as c:
        yield c


@pytest.fixture
async def conn(settings):
    c = await db.connect(settings.db_path)
    yield c
    await c.close()


@pytest.fixture
def advance(monkeypatch):
    offset = {"v": 0.0}
    monkeypatch.setattr(clock, "now", lambda: time.time() + offset["v"])

    def _advance(seconds: float) -> None:
        offset["v"] += seconds

    return _advance


async def authorize_code(app, settings, uid, scope=None, state="st1"):
    """Drive the browser part of the flow; returns (browser_client, code).

    The client is returned unclosed: callers that need the session cookies keep it.
    """
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mi")
    params = {
        "client_id": settings.oauth_client_id,
        "redirect_uri": settings.oauth_redirect_uri,
        "state": state,
        "response_type": "code",
    }
    if scope:
        params["scope"] = scope
    r = await c.get("/oauth/authorize", params=params)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    nxt = parse_qs(urlparse(r.headers["location"]).query)["next"][0]
    r = await c.post("/login", data={"username": uid, "password": PASSWORD, "next": nxt})
    assert r.status_code == 303, r.text
    r = await c.get(r.headers["location"])
    assert r.status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    form = {**params, "scope": scope or "profile approvals:read approvals:write docs:read",
            "decision": "allow", "csrf": csrf}
    r = await c.post("/oauth/authorize", data=form)
    assert r.status_code == 302, r.text
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == [state]
    return c, q["code"][0]


async def exchange(client, settings, code, redirect_uri=None):
    return await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri or settings.oauth_redirect_uri,
            "client_id": settings.oauth_client_id,
            "client_secret": settings.oauth_client_secret,
        },
    )


@pytest.fixture
async def tokens_for(app, settings, client):
    cache: dict = {}

    async def _get(uid: str, scope: str | None = None) -> dict:
        key = (uid, scope)
        if key not in cache:
            browser, code = await authorize_code(app, settings, uid, scope)
            r = await exchange(client, settings, code)
            assert r.status_code == 200, r.text
            await browser.aclose()
            cache[key] = r.json()
        return cache[key]

    return _get


@pytest.fixture
async def auth(tokens_for):
    async def _h(uid: str, scope: str | None = None) -> dict:
        t = await tokens_for(uid, scope)
        return {"Authorization": f"Bearer {t['access_token']}"}

    return _h