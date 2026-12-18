import sqlite3

from mock_internal import users
from tests.mock_internal.conftest import authorize_code, exchange


def test_full_flow_and_me(client, auth):
    r = client.get("/api/me", headers=auth("zhangsan"))
    assert r.status_code == 200
    body = r.json()
    assert body["uid"] == "zhangsan" and body["department"] == "采购部" and body["status"] == "active"


def test_no_token_or_garbage_token_is_401(client):
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/me", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_redirect_uri_mismatch_shows_error_without_redirect(client, settings):
    r = client.get(
        "/oauth/authorize",
        params={"client_id": settings.oauth_client_id, "redirect_uri": "http://evil.example/cb",
                "response_type": "code", "state": "x"},
        follow_redirects=False,
    )
    assert r.status_code == 400 and "location" not in r.headers


def test_prefix_redirect_uri_is_rejected(client, settings):
    r = client.get(
        "/oauth/authorize",
        params={"client_id": settings.oauth_client_id, "redirect_uri": settings.oauth_redirect_uri + "/x",
                "response_type": "code"},
        follow_redirects=False,
    )
    assert r.status_code == 400


def test_code_expires_after_60s(app, client, settings, advance):
    _, code = authorize_code(app, settings, "zhangsan")
    advance(61)
    assert exchange(client, settings, code).status_code == 400


def test_code_reuse_revokes_issued_tokens(app, client, settings):
    _, code = authorize_code(app, settings, "zhangsan")
    first = exchange(client, settings, code).json()
    assert client.get("/api/me", headers={"Authorization": f"Bearer {first['access_token']}"}).status_code == 200
    assert exchange(client, settings, code).status_code == 400
    assert client.get("/api/me", headers={"Authorization": f"Bearer {first['access_token']}"}).status_code == 401


def test_code_bound_to_redirect_uri_and_client_secret(app, client, settings):
    _, code = authorize_code(app, settings, "zhangsan")
    assert exchange(client, settings, code, redirect_uri="http://other/cb").status_code == 400
    r = client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                    "redirect_uri": settings.oauth_redirect_uri, "client_id": settings.oauth_client_id,
                    "client_secret": "wrong"})
    assert r.status_code == 401


def test_refresh_rotation_and_reuse_revokes_chain(client, settings, tokens_for):
    t1 = tokens_for("zhangsan")

    def refresh(tok):
        return client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok,
                           "client_id": settings.oauth_client_id, "client_secret": settings.oauth_client_secret})

    r = refresh(t1["refresh_token"])
    assert r.status_code == 200
    t2 = r.json()
    assert client.get("/api/me", headers={"Authorization": f"Bearer {t2['access_token']}"}).status_code == 200
    assert refresh(t1["refresh_token"]).status_code == 400  # reuse of the rotated token
    assert client.get("/api/me", headers={"Authorization": f"Bearer {t2['access_token']}"}).status_code == 401
    assert refresh(t2["refresh_token"]).status_code == 400


def test_access_token_expires_and_revoke(client, settings, tokens_for, advance):
    t = tokens_for("zhangsan")
    h = {"Authorization": f"Bearer {t['access_token']}"}
    assert client.get("/api/me", headers=h).status_code == 200
    advance(15 * 60 + 1)
    assert client.get("/api/me", headers=h).status_code == 401


def test_revoke_endpoint(client, settings, tokens_for):
    t = tokens_for("lisi")
    r = client.post("/oauth/revoke", data={"token": t["refresh_token"], "client_id": settings.oauth_client_id,
                    "client_secret": settings.oauth_client_secret})
    assert r.status_code == 200
    assert client.get("/api/me", headers={"Authorization": f"Bearer {t['access_token']}"}).status_code == 401


def test_disabled_user_cannot_login(app, settings):
    from fastapi.testclient import TestClient

    c = TestClient(app, follow_redirects=False)
    r = c.post("/login", data={"username": "qianqi", "password": "ChangeMe123!", "next": "/admin"})
    assert r.status_code == 401


def test_disable_takes_effect_on_next_request_and_emits_event(client, conn, auth):
    h = auth("zhangsan")
    assert client.get("/api/me", headers=h).status_code == 200
    users.set_status(conn, "zhangsan", "disabled")
    assert client.get("/api/me", headers=h).status_code == 401
    ev = conn.execute("SELECT type,data_json FROM event_outbox").fetchall()
    assert [(e["type"], e["data_json"]) for e in ev] == [("user.disabled", '{"uid": "zhangsan"}')]
    users.set_status(conn, "zhangsan", "active")
    assert conn.execute("SELECT type FROM event_outbox ORDER BY created_at DESC").fetchone()["type"] == "user.enabled"


def test_scope_enforced(client, auth):
    h = auth("zhangsan", scope="profile")
    assert client.get("/api/me", headers=h).status_code == 200
    assert client.get("/api/approvals", headers=h).status_code == 403
    assert client.post("/api/docs/search", json={"query": "报销"}, headers=h).status_code == 403


def test_no_plaintext_secrets_in_db(settings, conn, tokens_for):
    t = tokens_for("zhangsan")
    dump = "\n".join(conn.iterdump())
    for secret in (t["access_token"], t["refresh_token"], "ChangeMe123!", settings.oauth_client_secret):
        assert secret not in dump
    assert isinstance(conn, sqlite3.Connection)


def test_consent_requires_csrf(app, settings):
    c, _ = authorize_code(app, settings, "zhangsan")
    r = c.post("/oauth/authorize", data={"client_id": settings.oauth_client_id,
               "redirect_uri": settings.oauth_redirect_uri, "scope": "profile", "decision": "allow", "csrf": "bad"})
    assert r.status_code == 400
