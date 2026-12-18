"""OAuth 2.0 authorization-code flow, login page and token endpoints (docs/01 §4.2)."""

import base64
import hashlib
import hmac
import json
import sqlite3
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from common import clock
from mock_internal import db
from mock_internal.auth import sessions, tokens
from mock_internal.auth.deps import get_conn
from mock_internal.auth.passwords import burn_time, verify_password

router = APIRouter()


def _render(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, name, ctx, status_code=status)


def _error_page(request: Request, message: str) -> HTMLResponse:
    return _render(request, "error.html", 400, message=message)


def safe_next(value: str | None) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/admin"


def current_session(request: Request, conn: sqlite3.Connection):
    return sessions.get(conn, request.cookies.get(sessions.COOKIE))


def _check_authorize_params(
    conn: sqlite3.Connection, client_id: str, redirect_uri: str, response_type: str, scope: str | None
) -> tuple[sqlite3.Row | None, str, str | None]:
    """Returns (client, granted_scope, error). Any error means: show an error page, never redirect."""
    client = conn.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
    if not client:
        return None, "", "unknown client"
    if redirect_uri not in json.loads(client["redirect_uris_json"]):
        return None, "", "redirect_uri mismatch"
    if response_type != "code":
        return None, "", "unsupported response_type"
    requested = scope.split() if scope else list(tokens.SCOPES)
    if any(s not in tokens.SCOPES for s in requested):
        return None, "", "unknown scope"
    return client, " ".join(requested), None


@router.get("/login")
def login_page(request: Request, next: str = "/admin"):
    return _render(request, "login.html", next=safe_next(next), error=None)


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/admin"),
    conn: sqlite3.Connection = Depends(get_conn),
):
    user = conn.execute("SELECT * FROM users WHERE uid=?", (username,)).fetchone()
    ok = False
    if user:
        ok = verify_password(password, user["password_hash"])
    else:
        burn_time(password)
    if not ok or user["status"] != "active":
        return _render(request, "login.html", 401, next=safe_next(next), error="用户名或密码错误")
    with db.tx(conn):
        sid, _ = sessions.create(conn, user["uid"])
    resp = RedirectResponse(safe_next(next), status_code=303)
    resp.set_cookie(sessions.COOKIE, sid, httponly=True, samesite="lax", max_age=sessions.SESSION_TTL)
    return resp


@router.post("/logout")
def logout(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    with db.tx(conn):
        sessions.destroy(conn, request.cookies.get(sessions.COOKIE))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(sessions.COOKIE)
    return resp


@router.get("/oauth/authorize")
def authorize(
    request: Request,
    client_id: str = "",
    redirect_uri: str = "",
    state: str = "",
    scope: str | None = None,
    response_type: str = "",
    conn: sqlite3.Connection = Depends(get_conn),
):
    client, granted, err = _check_authorize_params(conn, client_id, redirect_uri, response_type, scope)
    if err:
        return _error_page(request, err)
    sess = current_session(request, conn)
    if not sess:
        here = "/oauth/authorize?" + urlencode(
            {"client_id": client_id, "redirect_uri": redirect_uri, "state": state, "scope": granted,
             "response_type": response_type}, quote_via=quote)
        return RedirectResponse("/login?" + urlencode({"next": here}), status_code=303)
    return _render(
        request, "consent.html", client_name=client["name"], scopes=granted.split(), user_name=sess["user_name"],
        csrf=sess["csrf"], client_id=client_id, redirect_uri=redirect_uri, state=state, scope=granted,
    )


@router.post("/oauth/authorize")
def authorize_decision(
    request: Request,
    client_id: str = Form(""),
    redirect_uri: str = Form(""),
    state: str = Form(""),
    scope: str = Form(""),
    decision: str = Form(""),
    csrf: str = Form(""),
    conn: sqlite3.Connection = Depends(get_conn),
):
    client, granted, err = _check_authorize_params(conn, client_id, redirect_uri, "code", scope)
    if err:
        return _error_page(request, err)
    sess = current_session(request, conn)
    if not sess or not hmac.compare_digest(sess["csrf"], csrf):
        return _error_page(request, "session expired or invalid request")

    def back(params: dict) -> RedirectResponse:
        if state:
            params["state"] = state
        sep = "&" if "?" in redirect_uri else "?"
        return RedirectResponse(redirect_uri + sep + urlencode(params), status_code=302)

    if decision != "allow":
        return back({"error": "access_denied"})
    code = tokens.new_secret()
    with db.tx(conn):
        conn.execute(
            "INSERT INTO auth_codes(code_hash,client_id,uid,redirect_uri,scope,expires_at) VALUES(?,?,?,?,?,?)",
            (tokens.hash_token(code), client_id, sess["uid"], redirect_uri, granted, clock.now() + tokens.CODE_TTL),
        )
    return back({"code": code})


# --- token endpoints ----------------------------------------------------------


def _oauth_error(code: str, description: str = "", status: int = 400) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Basic"
    return JSONResponse({"error": code, "error_description": description}, status_code=status, headers=headers)


def _client_credentials(request: Request, form_id: str | None, form_secret: str | None):
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            cid, _, secret = base64.b64decode(auth[6:]).decode().partition(":")
            return cid, secret
        except Exception:
            return None, None
    return form_id, form_secret


def _authenticate_client(conn: sqlite3.Connection, cid: str | None, secret: str | None):
    if not cid or not secret:
        return None
    row = conn.execute("SELECT * FROM oauth_clients WHERE client_id=?", (cid,)).fetchone()
    if not row:
        burn_time(secret)
        return None
    if not hmac.compare_digest(row["client_secret_hash"], hashlib.sha256(secret.encode()).hexdigest()):
        return None
    return row


@router.post("/oauth/token")
def token(
    request: Request,
    grant_type: str = Form(""),
    code: str = Form(""),
    redirect_uri: str = Form(""),
    refresh_token: str = Form(""),
    client_id: str | None = Form(None),
    client_secret: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
):
    cid, secret = _client_credentials(request, client_id, client_secret)
    client = _authenticate_client(conn, cid, secret)
    if not client:
        return _oauth_error("invalid_client", status=401)

    if grant_type == "authorization_code":
        return _exchange_code(conn, client, code, redirect_uri)
    if grant_type == "refresh_token":
        return _refresh(conn, client, refresh_token)
    return _oauth_error("unsupported_grant_type")


def _exchange_code(conn: sqlite3.Connection, client: sqlite3.Row, code: str, redirect_uri: str):
    code_hash = tokens.hash_token(code)
    with db.tx(conn):
        row = conn.execute("SELECT * FROM auth_codes WHERE code_hash=?", (code_hash,)).fetchone()
        if not row:
            return _oauth_error("invalid_grant", "unknown code")
        if row["used_at"] is not None:
            # replay: revoke everything issued from this code (RFC 6749 §4.1.2)
            tokens.revoke_chain(conn, code_hash)
            return _oauth_error("invalid_grant", "code already used")
        if row["expires_at"] <= clock.now():
            return _oauth_error("invalid_grant", "code expired")
        if row["client_id"] != client["client_id"] or row["redirect_uri"] != redirect_uri:
            return _oauth_error("invalid_grant", "client or redirect_uri mismatch")
        user = conn.execute("SELECT status FROM users WHERE uid=?", (row["uid"],)).fetchone()
        if not user or user["status"] != "active":
            return _oauth_error("invalid_grant", "user disabled")
        conn.execute("UPDATE auth_codes SET used_at=? WHERE code_hash=?", (clock.now(), code_hash))
        pair = tokens.issue_pair(conn, row["uid"], client["client_id"], row["scope"], chain_id=code_hash)
    return JSONResponse(pair, headers={"Cache-Control": "no-store"})


def _refresh(conn: sqlite3.Connection, client: sqlite3.Row, refresh_token: str):
    with db.tx(conn):
        row = tokens.lookup(conn, refresh_token, "refresh")
        if not row or row["client_id"] != client["client_id"]:
            return _oauth_error("invalid_grant", "unknown refresh token")
        if row["revoked_at"] is not None:
            # a rotated/revoked refresh token was presented again: treat the chain as leaked
            tokens.revoke_chain(conn, row["chain_id"])
            return _oauth_error("invalid_grant", "refresh token reused")
        if row["expires_at"] <= clock.now():
            return _oauth_error("invalid_grant", "refresh token expired")
        user = conn.execute("SELECT status FROM users WHERE uid=?", (row["uid"],)).fetchone()
        if not user or user["status"] != "active":
            return _oauth_error("invalid_grant", "user disabled")
        conn.execute("UPDATE tokens SET revoked_at=? WHERE token_hash=?", (clock.now(), row["token_hash"]))
        pair = tokens.issue_pair(conn, row["uid"], client["client_id"], row["scope"], chain_id=row["chain_id"])
    return JSONResponse(pair, headers={"Cache-Control": "no-store"})


@router.post("/oauth/revoke")
def revoke(
    request: Request,
    token: str = Form(""),
    client_id: str | None = Form(None),
    client_secret: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
):
    cid, secret = _client_credentials(request, client_id, client_secret)
    client = _authenticate_client(conn, cid, secret)
    if not client:
        return _oauth_error("invalid_client", status=401)
    with db.tx(conn):
        row = tokens.lookup(conn, token)
        if row and row["client_id"] == client["client_id"]:
            tokens.revoke_chain(conn, row["chain_id"])
    return JSONResponse({})
