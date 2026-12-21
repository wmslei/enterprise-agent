import hashlib
import secrets

import aiosqlite

from control_plane import db
from control_plane.audit import Audit
from control_plane.config import Settings
from control_plane.identity.vault import SYSTEM
from common import clock
from common.ids import new_id


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class IdentityService:
    """agent_user lifecycle and mapping B (internal uid <-> agent_user_id)."""

    def __init__(self, conn: aiosqlite.Connection, settings: Settings, audit: Audit):
        self.conn = conn
        self.s = settings
        self.audit = audit

    # --- lookups -----------------------------------------------------------

    async def get(self, agent_user_id: str):
        return await db.fetchone(self.conn, "SELECT * FROM agent_users WHERE agent_user_id=?", (agent_user_id,))

    async def status(self, agent_user_id: str) -> str | None:
        r = await self.get(agent_user_id)
        return r["status"] if r else None

    async def by_external_uid(self, uid: str) -> str | None:
        r = await db.fetchone(
            self.conn,
            "SELECT agent_user_id FROM identity_map_b WHERE system=? AND external_uid=?", (SYSTEM, uid))
        return r["agent_user_id"] if r else None

    async def external_uid(self, agent_user_id: str) -> str | None:
        r = await db.fetchone(
            self.conn,
            "SELECT external_uid FROM identity_map_b WHERE system=? AND agent_user_id=?",
            (SYSTEM, agent_user_id))
        return r["external_uid"] if r else None

    # --- creation / removal ---------------------------------------------------

    async def ensure(self, external_uid: str, display_name: str) -> tuple[str, bool]:
        """Reuse the agent_user mapped to this internal account, or create one. Returns (id, created)."""
        existing = await self.by_external_uid(external_uid)
        if existing:
            return existing, False
        agent_user_id = new_id("u")
        now = clock.now()
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO agent_users(agent_user_id,display_name,status,created_at) VALUES(?,?,'active',?)",
                agent_user_id, display_name, now)
            await db.run(
                self.conn,
                "INSERT INTO identity_map_b(agent_user_id,system,external_uid,created_at) VALUES(?,?,?,?)",
                agent_user_id, SYSTEM, external_uid, now)
            await self.audit.write(agent_user_id, "hub", "agent_user.created")
        return agent_user_id, True

    async def delete_new(self, agent_user_id: str) -> None:
        async with db.tx(self.conn):
            await db.run(self.conn, "DELETE FROM identity_map_b WHERE agent_user_id=?", (agent_user_id,))
            await db.run(self.conn, "DELETE FROM vault_tokens WHERE agent_user_id=?", (agent_user_id,))
            await db.run(self.conn, "DELETE FROM agent_users WHERE agent_user_id=?", (agent_user_id,))

    # --- bind sessions ---------------------------------------------------------

    async def create_bind_session(self, kind: str, bind_state: str | None = None,
                                  agent_user_id: str | None = None) -> str:
        """Returns the raw OAuth state. For reauth it doubles as the one-time ticket."""
        raw = "bst_" + secrets.token_urlsafe(24)
        now = clock.now()
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO bind_sessions(oauth_state_hash,kind,bind_state,agent_user_id,created_at,expires_at) "
                "VALUES(?,?,?,?,?,?)", (sha(raw), kind, bind_state, agent_user_id, now, now + self.s.bind_session_ttl))
        return raw

    async def get_bind_session(self, raw: str):
        return await db.fetchone(self.conn, "SELECT * FROM bind_sessions WHERE oauth_state_hash=?", (sha(raw),))

    async def attach_nonce(self, raw: str, nonce: str) -> bool:
        """First visit only: a second visit to the same ticket is rejected."""
        async with db.tx(self.conn):
            cur = await self.conn.execute(
                "UPDATE bind_sessions SET nonce_hash=? WHERE oauth_state_hash=? AND nonce_hash IS NULL "
                "AND used_at IS NULL AND expires_at>?", (sha(nonce), sha(raw), clock.now()))
            try:
                return cur.rowcount == 1
            finally:
                await cur.close()

    async def consume_bind_session(self, raw: str, nonce: str):
        """Atomically validate and mark used. Returns the row, or None if invalid."""
        now = clock.now()
        async with db.tx(self.conn):
            row = await self.get_bind_session(raw)
            if (not row or row["used_at"] is not None or row["expires_at"] <= now
                    or not row["nonce_hash"] or not secrets.compare_digest(row["nonce_hash"], sha(nonce))):
                return None
            await db.run(self.conn, "UPDATE bind_sessions SET used_at=? WHERE oauth_state_hash=?", (now, sha(raw)))
            return row

    # --- notices (rate-limited user-facing messages) ---------------------------

    async def should_notify(self, agent_user_id: str, kind: str) -> bool:
        now = clock.now()
        async with db.tx(self.conn):
            r = await db.fetchone(
                self.conn,
                "SELECT last_at FROM notices WHERE agent_user_id=? AND kind=?", (agent_user_id, kind))
            if r and now - r["last_at"] < self.s.notice_interval:
                return False
            await db.run(
                self.conn,
                "INSERT INTO notices(agent_user_id,kind,last_at) VALUES(?,?,?) "
                "ON CONFLICT(agent_user_id,kind) DO UPDATE SET last_at=excluded.last_at", (agent_user_id, kind, now))
            return True
