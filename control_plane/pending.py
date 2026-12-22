import hashlib
import json
import secrets

import aiosqlite

from control_plane import db
from control_plane.audit import Audit
from control_plane.config import Settings
from common import clock

TERMINAL = ("executed", "failed", "expired", "cancelled", "superseded")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def params_hash(params: dict) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class PendingService:
    """State machine for actions that wait for explicit user confirmation (docs/03 §10)."""

    def __init__(self, conn: aiosqlite.Connection, settings: Settings, audit: Audit):
        self.conn = conn
        self.s = settings
        self.audit = audit

    async def create(self, agent_user_id: str, type_: str, target: str, params: dict, source_version: int,
                     allowed_actions: list[str], origin: str,
                     card_msg_id: str | None = None) -> tuple[str, list]:
        """Returns (raw_token, superseded_rows). One pending per (user, type, target)."""
        token = "act_" + secrets.token_urlsafe(24)
        th = hash_token(token)
        now = clock.now()
        async with db.tx(self.conn):
            old = await db.fetchall(
                self.conn,
                "SELECT * FROM pending_actions WHERE agent_user_id=? AND type=? AND target=? AND status='pending'",
                (agent_user_id, type_, target))
            for o in old:
                await db.run(
                    self.conn, "UPDATE pending_actions SET status='superseded', consumed_at=? WHERE token_hash=?",
                    now, o["token_hash"])
                await self.audit.write(agent_user_id, "workflow", "pending.superseded", o["token_hash"][:12],
                                       {"reason": "replaced"})
            await db.run(
                self.conn,
                "INSERT INTO pending_actions(token_hash,agent_user_id,type,target,params_json,params_hash,"
                "source_version,allowed_actions_json,status,card_msg_id,created_at,expires_at,origin) "
                "VALUES(?,?,?,?,?,?,?,?,'pending',?,?,?,?)",
                th, agent_user_id, type_, target, json.dumps(params, sort_keys=True), params_hash(params),
                source_version, json.dumps(allowed_actions), card_msg_id, now, now + self.s.pending_ttl, origin)
            await self.audit.write(agent_user_id, origin, "pending.created", th[:12],
                                   {"type": type_, "target": target, "version": source_version})
        return token, old

    async def set_card(self, token_hash: str, card_msg_id: str) -> None:
        async with db.tx(self.conn):
            await db.run(self.conn, "UPDATE pending_actions SET card_msg_id=? WHERE token_hash=?",
                         card_msg_id, token_hash)

    async def get(self, token: str):
        return await db.fetchone(self.conn, "SELECT * FROM pending_actions WHERE token_hash=?", (hash_token(token),))

    async def by_hash(self, token_hash: str):
        return await db.fetchone(self.conn, "SELECT * FROM pending_actions WHERE token_hash=?", (token_hash,))

    async def cas_executing(self, token_hash: str, action_id: str) -> bool:
        async with db.tx(self.conn):
            cur = await self.conn.execute(
                "UPDATE pending_actions SET status='executing', consumed_at=?, attempts=attempts+1, chosen_action=? "
                "WHERE token_hash=? AND status='pending'", (clock.now(), action_id, token_hash))
            try:
                return cur.rowcount == 1
            finally:
                await cur.close()

    async def finish(self, token_hash: str, status: str, result: dict | None = None, chosen: str | None = None,
                     from_status: tuple = ("pending", "executing")) -> bool:
        assert status in TERMINAL
        marks = ",".join("?" * len(from_status))
        async with db.tx(self.conn):
            row = await self.by_hash(token_hash)
            cur = await self.conn.execute(
                f"UPDATE pending_actions SET status=?, result_json=?, chosen_action=COALESCE(?,chosen_action), "
                f"consumed_at=COALESCE(consumed_at,?) WHERE token_hash=? AND status IN ({marks})",
                (status, json.dumps(result) if result else None, chosen, clock.now(), token_hash, *from_status))
            try:
                ok = cur.rowcount == 1
            finally:
                await cur.close()
            if ok:
                await self.audit.write(row["agent_user_id"], "workflow", f"pending.{status}", token_hash[:12],
                                       result or {})
            return ok

    async def card_issued_in_run(self, run_id: str) -> bool:
        """True if a confirm card was queued during this run (origin='run:<id>')."""
        r = await db.fetchone(self.conn, "SELECT COUNT(*) c FROM pending_actions WHERE origin=?",
                              (f"run:{run_id}",))
        return r["c"] > 0

    async def pending_for_target(self, type_: str, target: str) -> list:
        return await db.fetchall(
            self.conn,
            "SELECT * FROM pending_actions WHERE type=? AND target=? AND status='pending'", (type_, target))

    async def active_for_user(self, agent_user_id: str) -> list:
        return await db.fetchall(
            self.conn,
            "SELECT * FROM pending_actions WHERE agent_user_id=? AND status IN ('pending','executing')",
            (agent_user_id,))

    async def due_expired(self) -> list:
        return await db.fetchall(
            self.conn,
            "SELECT * FROM pending_actions WHERE status='pending' AND expires_at<=?", (clock.now(),))

    async def stuck_executing(self) -> list:
        return await db.fetchall(
            self.conn,
            "SELECT * FROM pending_actions WHERE status='executing' AND consumed_at<=?",
            (clock.now() - self.s.executing_retry_after,))
