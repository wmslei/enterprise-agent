"""OAuth 2.0 authorization-code flow, login page and token endpoints (docs/01 §4.2).

Built per system (docs/10 §4.3): `build_router(system)` is mounted at /{system},
so every endpoint, cookie and token is namespaced to one logical system.
"""

import base64
import hashlib
import hmac
import json
from urllib.parse import quote, urlencode

import aiosqlite
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from common import clock
from mock_internal import db
from mock_internal.auth import sessions, tokens
from mock_internal.auth.deps import get_conn
from mock_internal.auth.passwords import burn_time, verify_password
from mock_internal.config import DEMO_PASSWORD


def _render(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, name, ctx, status_code=status)


def _error_page(request: Request, message: str) -> HTMLResponse:
    return _render(request, "error.html", 400, message=message)


def safe_next(value: str | None) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/admin"


async def current_session(request: Request, conn: aiosqlite.Connection, system: str = "oa"):
    """Browser session for a system; used by admin pages (OA) too."""
    return await sessions.get(conn, request.cookies.get(sessions.cookie_name(system)), system)


def build_router(system: str) -> APIRouter:
    router = APIRouter()
    base = f"/{system}"
    cookie = sessions.cookie_name(system)

    async def _check_authorize_params(
        conn: aiosqlite.Connection, client_id: str, redirect_uri: str, response_type: str, scope: str | None
    ) -> tuple[aiosqlite.Row | None, str, str | None]:
        """Returns (client, granted_scope, error). Any error means: show an error page, never redirect."""
        client = await db.fetchone(
            conn, "SELECT * FROM oauth_clients WHERE client_id=? AND system=?", client_id, system)
        if not client:
            return None, "", "unknown client"
        if redirect_uri not in json.loads(client["redirect_uris_json"]):
            return None, "", "redirect_uri mismatch"
        if response_type != "code":
            return None, "", "unsupported response_type"
        requested = scope.split() if scope else list(tokens.SCOPES[system])
        if any(s not in tokens.SCOPES[system] for s in requested):
            return None, "", "unknown scope"
        return client, " ".join(requested), None

    @router.get("/login")
    async def login_page(request: Request, next: str = "/admin",
                         conn: aiosqlite.Connection = Depends(get_conn)):
        return _render(request, "login.html", next=safe_next(next), error=None, base=base,
                       demo_hint=await _demo_hint(conn))

    async def _demo_hint(conn: aiosqlite.Connection) -> str:
        """Login page aid: a few real usernames of this system plus the demo password.
        Seeded non-OA accounts carry a "<system>_" prefix (mock_internal.seed) —
        forgetting it is the most common cause of a 401 on this page."""
        rows = await db.fetchall(
            conn, "SELECT uid FROM users WHERE system=? AND status='active' ORDER BY rowid LIMIT 3", system)
        if not rows:
            return ""
        return "、".join(r["uid"] for r in rows) + f" 等；密码 {DEMO_PASSWORD}"

    @router.post("/login")
    async def login(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        next: str = Form("/admin"),
        conn: aiosqlite.Connection = Depends(get_conn),
    ):
        user = await db.fetchone(conn, "SELECT * FROM users WHERE uid=? AND system=?", username, system)
        ok = False
        if user:
            ok = verify_password(password, user["password_hash"])
        else:
            burn_time(password)
        if not ok or user["status"] != "active":
            return _render(request, "login.html", 401, next=safe_next(next), error="用户名或密码错误",
                           base=base, demo_hint=await _demo_hint(conn))
        async with db.tx(conn):
            sid, _ = await sessions.create(conn, user["uid"], system)
        resp = RedirectResponse(safe_next(next), status_code=303)
        resp.set_cookie(cookie, sid, httponly=True, samesite="lax", max_age=sessions.SESSION_TTL)
        return resp

    @router.post("/logout")
    async def logout(
        request: Request,
        next: str = Form("/admin"),
        conn: aiosqlite.Connection = Depends(get_conn),
    ):
        """Destroy the session, then send the browser to /login with `next` preserved,
        so switching accounts can return to the page that triggered the logout."""
        async with db.tx(conn):
            await sessions.destroy(conn, request.cookies.get(cookie))
        resp = RedirectResponse(base + "/login?" + urlencode({"next": safe_next(next)}), status_code=303)
        resp.delete_cookie(cookie)
        return resp

    @router.get("/oauth/authorize")
    async def authorize(
        request: Request,
        client_id: str = "",
        redirect_uri: str = "",
        state: str = "",
        scope: str | None = None,
        response_type: str = "",
        conn: aiosqlite.Connection = Depends(get_conn),
    ):
        client, granted, err = await _check_authorize_params(conn, client_id, redirect_uri, response_type, scope)
        if err:
            return _error_page(request, err)
        sess = await current_session(request, conn, system)
        here = base + "/oauth/authorize?" + urlencode(
            {"client_id": client_id, "redirect_uri": redirect_uri, "state": state, "scope": granted,
             "response_type": response_type}, quote_via=quote)
        if not sess:
            return RedirectResponse(base + "/login?" + urlencode({"next": here}), status_code=303)
        return _render(
            request, "consent.html", client_name=client["name"], scopes=granted.split(), user_name=sess["user_name"],
            csrf=sess["csrf"], client_id=client_id, redirect_uri=redirect_uri, state=state, scope=granted,
            after_login=here, base=base,
        )

    @router.post("/oauth/authorize")
    async def authorize_decision(
        request: Request,
        client_id: str = Form(""),
        redirect_uri: str = Form(""),
        state: str = Form(""),
        scope: str = Form(""),
        decision: str = Form(""),
        csrf: str = Form(""),
        conn: aiosqlite.Connection = Depends(get_conn),
    ):
        client, granted, err = await _check_authorize_params(conn, client_id, redirect_uri, "code", scope)
        if err:
            return _error_page(request, err)
        sess = await current_session(request, conn, system)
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
        async with db.tx(conn):
            await conn.execute(
                "INSERT INTO auth_codes(code_hash,client_id,uid,redirect_uri,scope,expires_at,system)"
                " VALUES(?,?,?,?,?,?,?)",
                (tokens.hash_token(code), client_id, sess["uid"], redirect_uri, granted,
                 clock.now() + tokens.CODE_TTL, system),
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

    async def _authenticate_client(conn: aiosqlite.Connection, cid: str | None, secret: str | None):
        if not cid or not secret:
            return None
        row = await db.fetchone(conn, "SELECT * FROM oauth_clients WHERE client_id=? AND system=?", cid, system)
        if not row:
            burn_time(secret)
            return None
        if not hmac.compare_digest(row["client_secret_hash"], hashlib.sha256(secret.encode()).hexdigest()):
            return None
        return row

    @router.post("/oauth/token")
    async def token(
        request: Request,
        grant_type: str = Form(""),
        code: str = Form(""),
        redirect_uri: str = Form(""),
        refresh_token: str = Form(""),
        client_id: str | None = Form(None),
        client_secret: str | None = Form(None),
        conn: aiosqlite.Connection = Depends(get_conn),
    ):
        cid, secret = _client_credentials(request, client_id, client_secret)
        client = await _authenticate_client(conn, cid, secret)
        if not client:
            return _oauth_error("invalid_client", status=401)

        if grant_type == "authorization_code":
            return await _exchange_code(conn, client, code, redirect_uri)
        if grant_type == "refresh_token":
            return await _refresh(conn, client, refresh_token)
        return _oauth_error("unsupported_grant_type")

    async def _exchange_code(conn: aiosqlite.Connection, client: aiosqlite.Row, code: str, redirect_uri: str):
        code_hash = tokens.hash_token(code)
        async with db.tx(conn):
            row = await db.fetchone(conn, "SELECT * FROM auth_codes WHERE code_hash=?", code_hash)
            if not row:
                return _oauth_error("invalid_grant", "unknown code")
            if row["used_at"] is not None:
                # replay: revoke everything issued from this code (RFC 6749 §4.1.2)
                await tokens.revoke_chain(conn, code_hash)
                return _oauth_error("invalid_grant", "code already used")
            if row["expires_at"] <= clock.now():
                return _oauth_error("invalid_grant", "code expired")
            if (row["client_id"] != client["client_id"] or row["redirect_uri"] != redirect_uri
                    or row["system"] != system):
                return _oauth_error("invalid_grant", "client or redirect_uri mismatch")
            user = await db.fetchone(conn, "SELECT status FROM users WHERE uid=?", row["uid"])
            if not user or user["status"] != "active":
                return _oauth_error("invalid_grant", "user disabled")
            await conn.execute("UPDATE auth_codes SET used_at=? WHERE code_hash=?", (clock.now(), code_hash))
            pair = await tokens.issue_pair(conn, row["uid"], client["client_id"], row["scope"],
                                           chain_id=code_hash, system=system)
        return JSONResponse(pair, headers={"Cache-Control": "no-store"})

    async def _refresh(conn: aiosqlite.Connection, client: aiosqlite.Row, refresh_token: str):
        async with db.tx(conn):
            row = await tokens.lookup(conn, refresh_token, "refresh")
            if not row or row["client_id"] != client["client_id"] or row["system"] != system:
                return _oauth_error("invalid_grant", "unknown refresh token")
            if row["revoked_at"] is not None:
                # a rotated/revoked refresh token was presented again: treat the chain as leaked
                await tokens.revoke_chain(conn, row["chain_id"])
                return _oauth_error("invalid_grant", "refresh token reused")
            if row["expires_at"] <= clock.now():
                return _oauth_error("invalid_grant", "refresh token expired")
            user = await db.fetchone(conn, "SELECT status FROM users WHERE uid=?", row["uid"])
            if not user or user["status"] != "active":
                return _oauth_error("invalid_grant", "user disabled")
            await conn.execute("UPDATE tokens SET revoked_at=? WHERE token_hash=?", (clock.now(), row["token_hash"]))
            pair = await tokens.issue_pair(conn, row["uid"], client["client_id"], row["scope"],
                                           chain_id=row["chain_id"], system=system)
        return JSONResponse(pair, headers={"Cache-Control": "no-store"})

    @router.post("/oauth/revoke")
    async def revoke(
        request: Request,
        token: str = Form(""),
        client_id: str | None = Form(None),
        client_secret: str | None = Form(None),
        conn: aiosqlite.Connection = Depends(get_conn),
    ):
        cid, secret = _client_credentials(request, client_id, client_secret)
        client = await _authenticate_client(conn, cid, secret)
        if not client:
            return _oauth_error("invalid_client", status=401)
        async with db.tx(conn):
            row = await tokens.lookup(conn, token)
            if row and row["client_id"] == client["client_id"] and row["system"] == system:
                await tokens.revoke_chain(conn, row["chain_id"])
        return JSONResponse({})

    return router
