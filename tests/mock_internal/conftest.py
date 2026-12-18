import re
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from common import clock
from mock_internal import db
from mock_internal.app import create_app
from mock_internal.config import Settings
from mock_internal.seed import PASSWORD, seed


@pytest.fixture
def settings(tmp_path):
    s = Settings(db_path=str(tmp_path / "mi.db"), worker_enabled=False)
    seed(s)
    return s


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def conn(settings):
    c = db.connect(settings.db_path)
    yield c
    c.close()


@pytest.fixture
def advance(monkeypatch):
    offset = {"v": 0.0}
    monkeypatch.setattr(clock, "now", lambda: time.time() + offset["v"])

    def _advance(seconds: float) -> None:
        offset["v"] += seconds

    return _advance


def authorize_code(app, settings, uid, scope=None, state="st1"):
    """Drive the browser part of the flow; returns (browser_client, code)."""
    c = TestClient(app, follow_redirects=False)
    params = {
        "client_id": settings.oauth_client_id,
        "redirect_uri": settings.oauth_redirect_uri,
        "state": state,
        "response_type": "code",
    }
    if scope:
        params["scope"] = scope
    r = c.get("/oauth/authorize", params=params)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    nxt = parse_qs(urlparse(r.headers["location"]).query)["next"][0]
    r = c.post("/login", data={"username": uid, "password": PASSWORD, "next": nxt})
    assert r.status_code == 303, r.text
    r = c.get(r.headers["location"])
    assert r.status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    form = {**params, "scope": scope or "profile approvals:read approvals:write docs:read",
            "decision": "allow", "csrf": csrf}
    r = c.post("/oauth/authorize", data=form)
    assert r.status_code == 302, r.text
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == [state]
    return c, q["code"][0]


def exchange(client, settings, code, redirect_uri=None):
    return client.post(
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
def tokens_for(app, settings, client):
    cache: dict = {}

    def _get(uid: str, scope: str | None = None) -> dict:
        key = (uid, scope)
        if key not in cache:
            _, code = authorize_code(app, settings, uid, scope)
            r = exchange(client, settings, code)
            assert r.status_code == 200, r.text
            cache[key] = r.json()
        return cache[key]

    return _get


@pytest.fixture
def auth(tokens_for):
    def _h(uid: str, scope: str | None = None) -> dict:
        return {"Authorization": f"Bearer {tokens_for(uid, scope)['access_token']}"}

    return _h
