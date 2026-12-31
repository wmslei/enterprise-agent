"""SimpleChatAdapter: WebSocket realtime channel for dev/test (docs/02 §9.4).

Frames pushed to clients (docs/04 §2):
  {"kind": "message", "id": <int>, "direction": "out", "text": str, "version": int}
  {"kind": "card", "id": <int>, "direction": "out", "message_ref": str|null, "title", "summary",
   "details": [{"label","value"}], "actions": [{"id","label","style"}],
   "expires_at": float|null, "version": int}                       (confirm_request)
  {"kind": "card_update", "id": <int>, "direction": "out", "message_ref": str|null,
   "status": str, "text": str, "version": int}                     (action_result)
  {"kind": "message_deleted", "id": <int>, "direction": str, "version": int}  (deleted)
  {"kind": "ack", "id": <int>, "client_msg_id": str|null}
  {"kind": "error", "code": "too_long" | ...}
"""

import asyncio
import json
import logging
from collections import defaultdict

import aiosqlite

from common import clock
from common.models import ActionResult, ConfirmRequest, DeletedMessage, Message

from gateway import db
from gateway.adapters.base import ChannelTarget, SendResult

log = logging.getLogger("gateway.simple_chat")


class _Conn:
    """One live WebSocket for a chat account; sends are serialized per connection."""

    def __init__(self, ws):
        self.ws = ws
        self.lock = asyncio.Lock()

    async def push(self, frame: dict) -> bool:
        try:
            async with self.lock:
                await self.ws.send_text(json.dumps(frame, ensure_ascii=False))
            return True
        except Exception:
            return False


class SimpleChatAdapter:
    name = "simple_chat"
    supports_update = True

    def __init__(self, conn: aiosqlite.Connection, max_text: int = 16 * 1024,
                 tenant_id: str = "default"):
        self.conn = conn
        self.max_text = max_text
        self.tenant_id = tenant_id  # docs/14 T1: this channel app belongs to one tenant
        self.hub = None
        self._conns: dict[str, list[_Conn]] = defaultdict(list)
        self._reg_lock = asyncio.Lock()

    def on_hub(self, hub) -> None:
        self.hub = hub

    # --- registry -------------------------------------------------------------------

    async def _add(self, uid: str, conn: _Conn) -> None:
        async with self._reg_lock:
            self._conns[uid].append(conn)

    async def _remove(self, uid: str, conn: _Conn) -> None:
        async with self._reg_lock:
            lst = self._conns.get(uid, [])
            if conn in lst:
                lst.remove(conn)
            if not lst:
                self._conns.pop(uid, None)

    def is_online(self, uid: str) -> bool:
        return bool(self._conns.get(uid))

    async def push_to_user(self, uid: str, frame: dict) -> int:
        """Push a frame to every live connection of `uid`; returns the count delivered."""
        conns = list(self._conns.get(uid, []))
        if not conns:
            return 0
        results = await asyncio.gather(*(c.push(frame) for c in conns))
        return sum(1 for r in results if r)

    # --- ChannelAdapter protocol --------------------------------------------------------

    def _out_frame(self, row_id: int, message: Message, version: int, message_ref) -> dict:
        base = {"id": row_id, "direction": "out", "version": version}
        if isinstance(message, ConfirmRequest):
            return {"kind": "card", **base, "message_ref": message_ref,
                    "action_token": message.action_token,
                    "title": message.title, "summary": message.summary,
                    "details": [{"label": d.label, "value": d.value} for d in message.details],
                    "actions": [{"id": a.id, "label": a.label, "style": a.style} for a in message.actions],
                    "expires_at": message.expires_at.timestamp() if message.expires_at else None}
        if isinstance(message, ActionResult):
            return {"kind": "card_update", **base, "message_ref": message_ref,
                    "status": message.status, "text": message.text}
        if isinstance(message, DeletedMessage):
            return {"kind": "message_deleted", **base}
        return {"kind": "message", **base, "text": message.text}

    async def send(self, target: ChannelTarget, message: Message, *, message_ref=None) -> SendResult:
        now = clock.now()
        row = await db.fetchone(self.conn,
            "INSERT INTO chat_messages(channel_user_id,direction,payload_json,message_ref,delivered,created_at,updated_at,version) "
            "VALUES(?,?,?,?,0,?,?,1) RETURNING id",
            target.channel_user_id, "out",
            message.model_dump_json(), message_ref, now, now)
        row_id = row["id"]

        frame = self._out_frame(row_id, message, 1, message_ref)
        delivered = await self.push_to_user(target.channel_user_id, frame)
        if delivered:
            await db.run(self.conn, "UPDATE chat_messages SET delivered=1 WHERE id=?", row_id)
        return SendResult(ok=True, channel_message_id=str(row_id))

    async def update(self, target: ChannelTarget, channel_message_id: str, message: Message) -> SendResult:
        now = clock.now()
        row = await db.fetchone(self.conn,
            "UPDATE chat_messages SET version=version+1, payload_json=?, updated_at=? "
            "WHERE id=? AND channel_user_id=? RETURNING version, message_ref",
            message.model_dump_json(), now, int(channel_message_id), target.channel_user_id)
        if row is None:
            return SendResult(ok=False, error="message not found")
        frame = self._out_frame(int(channel_message_id), message, row["version"], row["message_ref"])
        await self.push_to_user(target.channel_user_id, frame)
        return SendResult(ok=True, channel_message_id=channel_message_id)

    # --- persistence helpers used by routes ------------------------------------------------

    async def record_inbound(self, uid: str, text: str) -> int:
        now = clock.now()
        row = await db.fetchone(self.conn,
            "INSERT INTO chat_messages(channel_user_id,direction,payload_json,delivered,created_at,updated_at,version) "
            "VALUES(?,'in',?,1,?,?,1) RETURNING id",
            uid, json.dumps({"type": "text", "text": text}, ensure_ascii=False), now, now)
        return row["id"]

    async def owned_message_ref(self, uid: str, message_ref: str | None) -> bool:
        if not message_ref:
            return False
        row = await db.fetchone(self.conn,
            "SELECT 1 FROM message_deliveries WHERE message_ref=? AND channel=? AND channel_user_id=?",
            message_ref, self.name, uid)
        return row is not None