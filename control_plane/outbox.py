import asyncio
import json

import aiosqlite

from control_plane import db
from control_plane.audit import Audit
from control_plane.gateway_client import GatewayClient
from control_plane.errors import Unavailable
from common import clock
from common.ids import new_id
from common.models import SendMessageRequest, UpdateMessageRequest

BACKOFF = [1, 5, 30, 120, 600]
MAX_ATTEMPTS = 8


class Outbox:
    """Every user-facing message is written here first, then delivered per user in order."""

    def __init__(self, conn: aiosqlite.Connection, gateway_client: GatewayClient, audit: Audit):
        self.conn = conn
        self.gateway_client = gateway_client
        self.audit = audit
        self._kick = asyncio.Event()

    # --- enqueue -------------------------------------------------------------

    async def send(self, agent_user_id: str, message: dict, context: dict | None = None, *,
                   mode: str = "push", must_deliver: bool = False) -> str:
        msg_id = new_id("out")
        req = SendMessageRequest.model_validate({
            "msg_id": msg_id, "to": agent_user_id, "message": message, "context": context,
            "delivery": {"mode": "reply" if context and mode == "reply" else "push", "must_deliver": must_deliver},
        })
        await self._insert(msg_id, agent_user_id, "send", req.model_dump(mode="json"))
        return msg_id

    async def update(self, agent_user_id: str, target_msg_id: str, message: dict) -> str:
        msg_id = new_id("out")
        UpdateMessageRequest.model_validate({"seq": 1, "message": message})
        await self._insert(msg_id, agent_user_id, "update", {"target_msg_id": target_msg_id, "message": message})
        return msg_id

    async def _insert(self, msg_id: str, uid: str, kind: str, payload: dict) -> None:
        now = clock.now()
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO outbox(msg_id,agent_user_id,kind,payload_json,next_attempt_at,created_at) "
                "VALUES(?,?,?,?,?,?)", msg_id, uid, kind, json.dumps(payload, ensure_ascii=False), now, now)
        self._kick.set()

    # --- delivery ------------------------------------------------------------

    async def process_due(self) -> int:
        """One pass over all users. Returns the number of rows that reached a final state this pass."""
        rows = await db.fetchall(self.conn, "SELECT DISTINCT agent_user_id FROM outbox WHERE status='pending'")
        users = [r["agent_user_id"] for r in rows]
        done = 0
        for uid in users:
            done += await self._drain_user(uid)
        return done

    async def _drain_user(self, uid: str) -> int:
        done = 0
        while True:
            row = await db.fetchone(
                self.conn,
                "SELECT * FROM outbox WHERE agent_user_id=? AND status='pending' ORDER BY seq LIMIT 1",
                (uid,))
            if not row or row["next_attempt_at"] > clock.now():
                return done  # head-of-line blocking keeps per-user order
            outcome = await self._attempt(row)
            if outcome == "wait":
                return done
            if outcome in ("sent", "dead"):
                done += 1
            else:  # retry scheduled
                return done

    async def _attempt(self, row) -> str:
        payload = json.loads(row["payload_json"])
        try:
            if row["kind"] == "send":
                status, body = await self.gateway_client.send(payload)
            else:
                rec = await db.fetchone(
                    self.conn, "SELECT * FROM message_records WHERE msg_id=?", (payload["target_msg_id"],))
                if not rec:
                    target = await db.fetchone(
                        self.conn, "SELECT status FROM outbox WHERE msg_id=?", (payload["target_msg_id"],))
                    if target and target["status"] != "dead":
                        return "wait"
                    await self._dead(row, "target_never_delivered")
                    return "dead"
                seq = rec["last_seq"] + 1
                status, body = await self.gateway_client.update(
                    rec["message_ref"], {"seq": seq, "message": payload["message"]})
        except Unavailable as e:
            return await self._retry(row, str(e))

        if status == 200:
            await self._sent(row, body, payload)
            return "sent"
        if status == 429 or status >= 500:
            return await self._retry(row, f"http_{status}")
        code = (body.get("error") or {}).get("details", {}).get("reason") or (body.get("error") or {}).get("code")
        await self._dead(row, f"http_{status}:{code}")
        return "dead"

    async def _sent(self, row, body: dict, payload: dict) -> None:
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE outbox SET status='sent', attempts=attempts+1 WHERE seq=?", (row["seq"],))
            if row["kind"] == "send":
                ref = body["message_ref"]
                await db.run(
                    self.conn,
                    "INSERT OR IGNORE INTO message_records(message_ref,msg_id,agent_user_id,last_seq,created_at) "
                    "VALUES(?,?,?,1,?)", ref, row["msg_id"], row["agent_user_id"], clock.now())
                await db.run(self.conn, "UPDATE pending_actions SET message_ref=? WHERE card_msg_id=?",
                             ref, row["msg_id"])
            else:
                await db.run(self.conn, "UPDATE message_records SET last_seq=last_seq+1 WHERE msg_id=?",
                             (payload["target_msg_id"],))

    async def _retry(self, row, error: str) -> str:
        attempts = row["attempts"] + 1
        if attempts >= MAX_ATTEMPTS:
            return await self._dead(row, error, attempts)
        delay = BACKOFF[min(attempts - 1, len(BACKOFF) - 1)]
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE outbox SET attempts=?, next_attempt_at=?, last_error=? WHERE seq=?",
                         attempts, clock.now() + delay, error, row["seq"])
        return "retry"

    async def _dead(self, row, error: str, attempts: int | None = None) -> str:
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE outbox SET status='dead', attempts=?, last_error=? WHERE seq=?",
                         attempts or row["attempts"] + 1, error, row["seq"])
            await self.audit.write(row["agent_user_id"], "core", "outbox.dead", row["msg_id"], {"error": error})
        return "dead"

    async def run_forever(self, interval: float = 0.5) -> None:
        while True:
            try:
                await self.process_due()
            except Exception:  # keep the worker alive
                pass
            try:
                await asyncio.wait_for(self._kick.wait(), interval)
            except asyncio.TimeoutError:
                pass
            self._kick.clear()
