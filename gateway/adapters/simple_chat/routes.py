"""HTTP + WebSocket routes for the simple_chat adapter (docs/02 §9.3-9.4).

Handlers read settings/adapter from `request.app.state` (or closure for the
WebSocket, which gets the adapter from the app at connect time)."""

import asyncio
import hashlib
import json
import secrets
from datetime import datetime

from fastapi import APIRouter, Request, WebSocket
from pydantic import BaseModel, StrictStr
from starlette.websockets import WebSocketDisconnect, WebSocketDisconnected

from common import clock
from common.errors import ApiError

from gateway import db

from gateway.adapters.base import ChannelAction, ChannelInbound


class RegisterRequest(BaseModel):
    username: StrictStr
    password: StrictStr


class LoginRequest(BaseModel):
    username: StrictStr
    password: StrictStr


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _uid_for_token(db_conn, token: str) -> str | None:
    if not token:
        return None
    row = await db.fetchone(db_conn,
        "SELECT channel_user_id, expires_at FROM chat_sessions WHERE token_hash=?",
        _hash_token(token))
    if row is None or row["expires_at"] <= clock.now():
        return None
    return row["channel_user_id"]


def _bearer(authorization: str | None) -> str:
    if authorization and authorization.startswith("Bearer "):
        return authorization[7:]
    return ""


def _epoch(iso: str | None):
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


def _frame_from_row(row) -> dict:
    """Rebuild a client frame from a stored message row (docs/04 §2.4)."""
    payload = json.loads(row["payload_json"])
    base = {"id": row["id"], "direction": row["direction"], "version": row["version"]}
    t = payload.get("type")
    if t == "confirm_request":
        return {"kind": "card", **base, "message_ref": row["message_ref"],
                "action_token": payload.get("action_token", ""),
                "title": payload.get("title", ""), "summary": payload.get("summary", ""),
                "details": payload.get("details", []), "actions": payload.get("actions", []),
                "expires_at": _epoch(payload.get("expires_at"))}
    if t == "action_result":
        return {"kind": "card_update", **base, "message_ref": row["message_ref"],
                "status": payload.get("status", ""), "text": payload.get("text", "")}
    if t == "deleted":
        return {"kind": "message_deleted", **base}
    return {"kind": "message", **base, "text": payload.get("text", "")}


def create_chat_router(settings) -> APIRouter:
    router = APIRouter()

    @router.post("/chat/register", status_code=201)
    async def register(request: Request, req: RegisterRequest):
        conn = request.app.state.conn
        if not settings.chat_allow_register:
            raise ApiError(403, "forbidden", "self registration is disabled")
        if not req.username or not req.password:
            raise ApiError(400, "bad_request", "username and password are required")
        from gateway.adapters.simple_chat import passwords
        existing = await db.fetchone(conn, "SELECT 1 FROM chat_accounts WHERE channel_user_id=?",
                                     req.username)
        if existing:
            raise ApiError(409, "conflict", "username already exists")
        await db.run(conn,
            "INSERT INTO chat_accounts(channel_user_id,display_name,password_hash,created_at) VALUES(?,?,?,?)",
            req.username, req.username, passwords.hash_password(req.password), clock.now())
        return {"channel_user_id": req.username}

    @router.post("/chat/login")
    async def login(request: Request, req: LoginRequest):
        conn = request.app.state.conn
        from gateway.adapters.simple_chat import passwords
        row = await db.fetchone(conn, "SELECT password_hash FROM chat_accounts WHERE channel_user_id=?",
                                req.username)
        if row is None or not passwords.verify_password(req.password, row["password_hash"]):
            raise ApiError(401, "unauthorized", "invalid username or password")
        token = secrets.token_urlsafe(32)
        now = clock.now()
        await db.run(conn,
            "INSERT INTO chat_sessions(token_hash,channel_user_id,expires_at,created_at) VALUES(?,?,?,?)",
            _hash_token(token), req.username, now + settings.chat_token_ttl, now)
        return {"token": token, "expires_in": settings.chat_token_ttl}

    @router.post("/chat/logout")
    async def logout(request: Request):
        """Server-side session invalidation; idempotent for unknown/expired tokens."""
        conn = request.app.state.conn
        token = _bearer(request.headers.get("authorization"))
        if token:
            await db.run(conn, "DELETE FROM chat_sessions WHERE token_hash=?", _hash_token(token))
        return {"ok": True}

    @router.get("/chat/history")
    async def history(request: Request, before_id: int | None = None, limit: int = 50):
        conn = request.app.state.conn
        uid = await _uid_for_token(conn, _bearer(request.headers.get("authorization")))
        if uid is None:
            raise ApiError(401, "unauthorized", "missing or invalid token")
        limit = max(1, min(limit, 200))
        if before_id is not None:
            rows = await db.fetchall(conn,
                "SELECT * FROM chat_messages WHERE channel_user_id=? AND id<? ORDER BY id DESC LIMIT ?",
                uid, before_id, limit)
        else:
            rows = await db.fetchall(conn,
                "SELECT * FROM chat_messages WHERE channel_user_id=? ORDER BY id DESC LIMIT ?",
                uid, limit)
        return {"messages": [_frame_from_row(r) for r in rows]}

    @router.websocket("/chat/ws")
    async def ws_endpoint(websocket: WebSocket):
        await websocket.accept()
        settings = websocket.app.state.settings
        adapter = websocket.app.state.adapter
        conn = websocket.app.state.conn

        # Step 1: hello frame within 5s.
        try:
            first = await asyncio.wait_for(websocket.receive_text(), 5.0)
        except asyncio.TimeoutError:
            await websocket.close(code=4408)
            return
        except (WebSocketDisconnect, WebSocketDisconnected):
            return
        try:
            hello = json.loads(first)
        except json.JSONDecodeError:
            await websocket.close(code=4400)
            return
        if not isinstance(hello, dict) or hello.get("kind") != "hello":
            await websocket.close(code=4400)
            return

        # Step 2: authenticate from the hello frame (docs/04: token never in URL/logs).
        frame_token = hello.get("token")
        uid = await _uid_for_token(conn, frame_token if isinstance(frame_token, str) else "")
        if uid is None:
            await websocket.close(code=4401)
            return

        from gateway.adapters.simple_chat.adapter import _Conn
        ws_conn = _Conn(websocket)
        await adapter._add(uid, ws_conn)

        # Binding state lives in gateway-back now (docs/13 §4); the ready frame
        # asks back over its signed REST endpoint.
        bound = await adapter.hub.back_outbox.binding_status(adapter.name, uid)
        await ws_conn.push({"kind": "ready", "channel_user_id": uid, "bound": bound})

        # Step 3: replay missed messages.
        last_seen = hello.get("last_seen_id")
        if isinstance(last_seen, int):
            rows = await db.fetchall(conn,
                "SELECT * FROM chat_messages WHERE channel_user_id=? AND direction='out' AND id>? "
                "ORDER BY id", uid, last_seen)
        else:
            rows = await db.fetchall(conn,
                "SELECT * FROM chat_messages WHERE channel_user_id=? AND direction='out' AND delivered=0 "
                "ORDER BY id", uid)
        for r in rows:
            await ws_conn.push(_frame_from_row(r))

        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    frame = json.loads(raw)
                except json.JSONDecodeError:
                    await ws_conn.push({"kind": "error", "code": "bad_frame"})
                    continue
                if not isinstance(frame, dict):
                    await ws_conn.push({"kind": "error", "code": "bad_frame"})
                    continue
                kind = frame.get("kind")
                if kind == "message":
                    text = frame.get("text")
                    if not isinstance(text, str) or not text:
                        await ws_conn.push({"kind": "error", "code": "bad_frame"})
                        continue
                    if len(text.encode()) > settings.chat_max_text:
                        await ws_conn.push({"kind": "error", "code": "too_long"})
                        continue
                    msg_id = await adapter.record_inbound(uid, text)
                    client_msg_id = frame.get("client_msg_id")
                    if not isinstance(client_msg_id, str) or len(client_msg_id) > 128:
                        client_msg_id = None
                    await ws_conn.push({"kind": "ack", "id": msg_id, "client_msg_id": client_msg_id})
                    hub = adapter.hub
                    if text.startswith("/"):
                        await hub.on_command(adapter.name, uid, text,
                                             conversation_ref=f"chat:{uid}")
                    else:
                        await hub.on_inbound(ChannelInbound(
                            channel=adapter.name, channel_user_id=uid,
                            channel_message_id=f"chat:{uid}:{msg_id}",
                            conversation_ref=f"chat:{uid}", scope="direct",
                            text=text, metadata={}))
                elif kind == "action":
                    if not await adapter.owned_message_ref(uid, frame.get("message_ref")):
                        await ws_conn.push({"kind": "error", "code": "unknown_message_ref"})
                        continue
                    await adapter.hub.on_action(ChannelAction(
                        channel=adapter.name, channel_user_id=uid,
                        action_token=frame.get("action_token", ""),
                        action_id=frame.get("action_id", ""),
                        message_ref=frame.get("message_ref"),
                        conversation_ref=f"chat:{uid}", metadata=frame.get("metadata") or {}))
                elif kind == "ping":
                    await ws_conn.push({"kind": "pong"})
                elif kind == "ack":
                    pass  # client-side cursor; nothing to persist server-side
                else:
                    await ws_conn.push({"kind": "error", "code": "bad_frame"})
        except (WebSocketDisconnect, WebSocketDisconnected):
            pass
        finally:
            await adapter._remove(uid, ws_conn)

    return router