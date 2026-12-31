"""Outbound queue: every user-facing message goes through here first (docs/13 §5).

Kinds:
- send:   a SendMessageRequest; targets are resolved from channel_bindings at
          enqueue time and front routes by conversation (reply mode) or targets.
- update: an UpdateMessageRequest for an already-sent message_ref.
- action: an ActionInvoked envelope forwarded to the panel webhook (§5.6).

Delivery is per-user strictly ordered (head-of-line blocking); retry with
backoff then dead-letter.
"""

import asyncio
import json
import logging

from gateway_back import db
from gateway_back.errors import Unavailable
from common import clock
from common.ids import new_id
from common.models import (SendMessageRequest, UpdateMessageRequest, SendContext,
                           ActionInvoked, Envelope)

log = logging.getLogger("gateway_back")

BACKOFF = [1, 5, 30, 120, 600]
MAX_ATTEMPTS = 8


class Outbox:
    def __init__(self, conn, front, panel, bindings_mod=None):
        self.conn = conn
        self.front = front
        self.panel = panel
        self._kick = asyncio.Event()
        self._stopping = False

    # --- enqueue --------------------------------------------------------------------

    async def send(self, agent_user_id: str, message: dict, context: dict | None = None,
                   mode: str = "push", must_deliver: bool = False,
                   run_id: str | None = None, msg_id: str | None = None) -> str:
        """Queue a user-facing message; returns the msg_id.

        context (dict with conversation_id/reply_to/channel_metadata) selects reply
        mode when present; targets are resolved from the user's active bindings.
        msg_id lets the caller (panel) keep its own id — panel-originated sends are
        idempotent on it and later card updates look the message up by msg_id.
        """
        from gateway_back import bindings as bindings_mod
        rows = await bindings_mod.list_active(self.conn, agent_user_id)
        targets = [{"channel": r["channel"], "channel_user_id": r["channel_user_id"],
                    "conversation_ref": {}, "metadata": {}} for r in rows]
        # docs/13 §5.2: the agent echoes context with the agent_user_id
        # pass-through key attached; it is agent-internal routing metadata and
        # is not part of SendContext.
        if context:
            context = {k: v for k, v in context.items() if k != "agent_user_id"}
        ctx = SendContext(**context) if context else None
        req = SendMessageRequest(
            msg_id=msg_id or new_id("msg"), to=agent_user_id, message=message, context=ctx,
            delivery={"mode": mode, "must_deliver": must_deliver}, targets=targets)
        msg_id = req.msg_id
        async with db.tx(self.conn):
            existing = await db.fetchone(self.conn, "SELECT 1 FROM outbox WHERE msg_id=?", (msg_id,))
            if existing is None:
                await db.run(
                    self.conn,
                    "INSERT INTO outbox(msg_id,agent_user_id,kind,payload_json,run_id,next_attempt_at,created_at) "
                    "VALUES(?,?,'send',?,?,?,?)",
                    msg_id, agent_user_id,
                    req.model_dump_json(exclude={"notice"}), run_id, clock.now(), clock.now())
                if run_id:
                    await db.run(
                        self.conn,
                        "INSERT OR REPLACE INTO run_cards(run_id,card_msg_id,created_at) VALUES(?,?,?)",
                        run_id, msg_id, clock.now())
        self._kick.set()
        return msg_id

    async def send_action(self, agent_user_id: str, action: ActionInvoked) -> str:
        """Queue an ActionInvoked forward to the panel webhook."""
        envelope = Envelope(event_id=new_id("evt"), type="action.invoked", ts=clock.now_iso(),
                            data=action.model_dump(mode="json")).model_dump(mode="json")
        msg_id = new_id("act")
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO outbox(msg_id,agent_user_id,kind,payload_json,next_attempt_at,created_at) "
                "VALUES(?,?,'action',?,?,?)",
                msg_id, agent_user_id,
                json.dumps(envelope, ensure_ascii=False, separators=(",", ":")), clock.now(), clock.now())
        self._kick.set()
        return msg_id

    async def update(self, agent_user_id: str, target_msg_id: str, message: dict) -> str | None:
        """Queue an update of an already-sent message. Returns None when the target
        was never delivered (nothing to update)."""
        row = await db.fetchone(
            self.conn, "SELECT message_ref, last_seq FROM message_records WHERE msg_id=? AND agent_user_id=?",
            (target_msg_id, agent_user_id))
        if row is None:
            return None
        seq = row["last_seq"] + 1
        UpdateMessageRequest.model_validate({"seq": seq, "message": message})  # shape check
        msg_id = new_id("msg")
        payload = {"message_ref": row["message_ref"], "seq": seq, "message": message}
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO outbox(msg_id,agent_user_id,kind,payload_json,next_attempt_at,created_at) "
                "VALUES(?,?,'update',?,?,?)",
                msg_id, agent_user_id,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")), clock.now(), clock.now())
        self._kick.set()
        return msg_id

    # --- delivery --------------------------------------------------------------------

    async def process_due(self, limit: int = 20) -> int:
        now = clock.now()
        rows = await db.fetchall(
            self.conn,
            "SELECT * FROM outbox WHERE status='pending' AND next_attempt_at<=? ORDER BY agent_user_id, seq LIMIT ?",
            (now, limit))
        by_user: dict = {}
        for r in rows:
            by_user.setdefault(r["agent_user_id"], []).append(r)
        tasks = [self._drain_user(uid, items) for uid, items in by_user.items()]
        if tasks:
            await asyncio.gather(*tasks)
        return len(rows)

    async def _drain_user(self, agent_user_id: str, rows: list) -> None:
        """Process one user's rows in seq order; stop on first failure (head-of-line blocking)."""
        for r in rows:
            ok = await self._attempt(r)
            if not ok:
                return

    async def _attempt(self, row) -> bool:
        payload = json.loads(row["payload_json"])
        try:
            if row["kind"] == "send":
                status, body = await self.front.send(payload)
                if status != 200:
                    raise Unavailable(f"front send http {status}")
                if body.get("status") == "failed":
                    # docs/13 §5: back tracks the sync delivered/failed result.
                    # A failed send delivered nothing, so retrying is safe.
                    errs = "; ".join(f"{d.get('channel')}: {d.get('error')}"
                                     for d in body.get("deliveries") or [])
                    raise Unavailable(f"front delivery failed [{errs}]")
                ref = body.get("message_ref")
                if not ref:
                    raise Unavailable("front send response missing message_ref")
                await self._sent(row["msg_id"], ref, body)
            elif row["kind"] == "update":
                mr = await db.fetchone(self.conn, "SELECT * FROM message_records WHERE message_ref=?",
                                       (payload["message_ref"],))
                if mr is None:
                    await self._dead(row, "unknown message_ref")
                    return True
                if mr["agent_user_id"] != row["agent_user_id"]:
                    raise Unavailable("message_ref belongs to another user")
                body_req = {"seq": payload["seq"], "message": payload["message"]}
                UpdateMessageRequest.model_validate(body_req)  # shape check
                status, _ = await self.front.update(payload["message_ref"], body_req)
                if status == 404:
                    await self._dead(row, "message_ref expired at front")
                    return True
                if status != 200:
                    raise Unavailable(f"front update http {status}")
                async with db.tx(self.conn):
                    await db.run(self.conn, "UPDATE message_records SET last_seq=? WHERE msg_id=?",
                                 (payload["seq"], mr["msg_id"]))
                    await db.run(self.conn, "UPDATE outbox SET status='sent' WHERE msg_id=?",
                                 (row["msg_id"],))
                log.info("outbox updated %s -> %s", payload["message_ref"], row["msg_id"])
            elif row["kind"] == "action":
                status, body = await self.panel.action_invoked(payload)
                if status not in (200, 202):
                    raise Unavailable(f"panel action http {status}")
                async with db.tx(self.conn):
                    await db.run(self.conn, "UPDATE outbox SET status='sent' WHERE msg_id=?",
                                 (row["msg_id"],))
                log.info("outbox action delivered: %s", row["msg_id"])
            else:
                raise Unavailable(f"unknown outbox kind {row['kind']}")
        except Unavailable as e:
            await self._retry(row, str(e))
            return False
        return True

    async def _sent(self, msg_id: str, message_ref: str, body: dict) -> None:
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE outbox SET status='sent' WHERE msg_id=?", (msg_id,))
            row = await db.fetchone(self.conn, "SELECT agent_user_id FROM outbox WHERE msg_id=?", (msg_id,))
            if row:
                await db.run(
                    self.conn,
                    "INSERT OR REPLACE INTO message_records(message_ref,msg_id,agent_user_id,last_seq,created_at) "
                    "VALUES(?,?,?,?,?)",
                    message_ref, msg_id, row["agent_user_id"], 1, clock.now())
        log.info("outbox delivered %s -> %s", msg_id, message_ref)

    async def _retry(self, row, error: str) -> None:
        n = row["attempts"] + 1
        if n >= MAX_ATTEMPTS:
            await self._dead(row, error)
            return
        delay = BACKOFF[min(n - 1, len(BACKOFF) - 1)]
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "UPDATE outbox SET attempts=?, last_error=?, next_attempt_at=? WHERE msg_id=?",
                (n, error[:500], clock.now() + delay, row["msg_id"]))
        log.warning("outbox %s attempt %d failed: %s (retry in %ds)", row["msg_id"], n, error, delay)

    async def _dead(self, row, error: str) -> None:
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE outbox SET status='dead', last_error=? WHERE msg_id=?",
                         (error[:500], row["msg_id"]))
        log.error("outbox %s DEAD: %s", row["msg_id"], error)

    async def run_forever(self, interval: float = 0.5) -> None:
        while not self._stopping:
            try:
                await self.process_due()
            except Exception:
                log.exception("outbox process error")
            try:
                await asyncio.wait_for(self._kick.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            self._kick.clear()

    async def stop(self) -> None:
        self._stopping = True
        self._kick.set()