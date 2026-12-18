import hashlib
import secrets
import sqlite3

from agent_core import db
from agent_core.audit import Audit
from agent_core.config import Settings
from agent_core.identity.vault import SYSTEM
from common import clock
from common.ids import new_id


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class IdentityService:
    """agent_user lifecycle and mapping B (internal uid <-> agent_user_id)."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings, audit: Audit):
        self.conn = conn
        self.s = settings
        self.audit = audit

    # --- lookups -----------------------------------------------------------

    def get(self, agent_user_id: str):
        return self.conn.execute("SELECT * FROM agent_users WHERE agent_user_id=?", (agent_user_id,)).fetchone()

    def status(self, agent_user_id: str) -> str | None:
        r = self.get(agent_user_id)
        return r["status"] if r else None

    def by_external_uid(self, uid: str) -> str | None:
        r = self.conn.execute(
            "SELECT agent_user_id FROM identity_map_b WHERE system=? AND external_uid=?", (SYSTEM, uid)).fetchone()
        return r["agent_user_id"] if r else None

    def external_uid(self, agent_user_id: str) -> str | None:
        r = self.conn.execute(
            "SELECT external_uid FROM identity_map_b WHERE system=? AND agent_user_id=?",
            (SYSTEM, agent_user_id)).fetchone()
        return r["external_uid"] if r else None

    # --- creation / removal ---------------------------------------------------

    def ensure(self, external_uid: str, display_name: str) -> tuple[str, bool]:
        """Reuse the agent_user mapped to this internal account, or create one. Returns (id, created)."""
        existing = self.by_external_uid(external_uid)
        if existing:
            return existing, False
        agent_user_id = new_id("u")
        now = clock.now()
        with db.tx(self.conn):
            self.conn.execute(
                "INSERT INTO agent_users(agent_user_id,display_name,status,created_at) VALUES(?,?,'active',?)",
                (agent_user_id, display_name, now))
            self.conn.execute(
                "INSERT INTO identity_map_b(agent_user_id,system,external_uid,created_at) VALUES(?,?,?,?)",
                (agent_user_id, SYSTEM, external_uid, now))
            self.audit.write(agent_user_id, "core", "agent_user.created")
        return agent_user_id, True

    def delete_new(self, agent_user_id: str) -> None:
        with db.tx(self.conn):
            self.conn.execute("DELETE FROM identity_map_b WHERE agent_user_id=?", (agent_user_id,))
            self.conn.execute("DELETE FROM vault_tokens WHERE agent_user_id=?", (agent_user_id,))
            self.conn.execute("DELETE FROM agent_users WHERE agent_user_id=?", (agent_user_id,))

    # --- bind sessions ---------------------------------------------------------

    def create_bind_session(self, kind: str, bind_state: str | None = None, agent_user_id: str | None = None) -> str:
        """Returns the raw OAuth state. For reauth it doubles as the one-time ticket."""
        raw = "bst_" + secrets.token_urlsafe(24)
        now = clock.now()
        with db.tx(self.conn):
            self.conn.execute(
                "INSERT INTO bind_sessions(oauth_state_hash,kind,bind_state,agent_user_id,created_at,expires_at) "
                "VALUES(?,?,?,?,?,?)", (sha(raw), kind, bind_state, agent_user_id, now, now + self.s.bind_session_ttl))
        return raw

    def get_bind_session(self, raw: str):
        return self.conn.execute("SELECT * FROM bind_sessions WHERE oauth_state_hash=?", (sha(raw),)).fetchone()

    def attach_nonce(self, raw: str, nonce: str) -> bool:
        """First visit only: a second visit to the same ticket is rejected."""
        with db.tx(self.conn):
            cur = self.conn.execute(
                "UPDATE bind_sessions SET nonce_hash=? WHERE oauth_state_hash=? AND nonce_hash IS NULL "
                "AND used_at IS NULL AND expires_at>?", (sha(nonce), sha(raw), clock.now()))
            return cur.rowcount == 1

    def consume_bind_session(self, raw: str, nonce: str):
        """Atomically validate and mark used. Returns the row, or None if invalid."""
        now = clock.now()
        with db.tx(self.conn):
            row = self.get_bind_session(raw)
            if (not row or row["used_at"] is not None or row["expires_at"] <= now
                    or not row["nonce_hash"] or not secrets.compare_digest(row["nonce_hash"], sha(nonce))):
                return None
            self.conn.execute("UPDATE bind_sessions SET used_at=? WHERE oauth_state_hash=?", (now, sha(raw)))
            return row

    # --- notices (rate-limited user-facing messages) ---------------------------

    def should_notify(self, agent_user_id: str, kind: str) -> bool:
        now = clock.now()
        with db.tx(self.conn):
            r = self.conn.execute(
                "SELECT last_at FROM notices WHERE agent_user_id=? AND kind=?", (agent_user_id, kind)).fetchone()
            if r and now - r["last_at"] < self.s.notice_interval:
                return False
            self.conn.execute(
                "INSERT INTO notices(agent_user_id,kind,last_at) VALUES(?,?,?) "
                "ON CONFLICT(agent_user_id,kind) DO UPDATE SET last_at=excluded.last_at", (agent_user_id, kind, now))
            return True
