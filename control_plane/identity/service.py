import hashlib
import secrets

import aiosqlite

from control_plane import db
from control_plane.audit import Audit
from control_plane.config import Settings
from common import clock


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class IdentityService:
    """Mapping B (per-system external uid <-> agent_user_id) + OAuth one-shot tickets.

    Since docs/13 the agent_user lifecycle (creation, status, emp_no merge) lives
    in gateway-back; the panel only keeps the (system, external_uid) mappings and
    the flow tickets. Cross-system merge happens in back's /bindings/ensure.
    """

    def __init__(self, conn: aiosqlite.Connection, settings: Settings, audit: Audit):
        self.conn = conn
        self.s = settings
        self.audit = audit

    # --- lookups -----------------------------------------------------------

    async def by_external_uid(self, system: str, uid: str) -> str | None:
        r = await db.fetchone(
            self.conn,
            "SELECT agent_user_id FROM identity_map_b WHERE system=? AND external_uid=?", (system, uid))
        return r["agent_user_id"] if r else None

    async def external_uid(self, agent_user_id: str, system: str) -> str | None:
        r = await db.fetchone(
            self.conn,
            "SELECT external_uid FROM identity_map_b WHERE system=? AND agent_user_id=?",
            (system, agent_user_id))
        return r["external_uid"] if r else None

    async def attach(self, system: str, agent_user_id: str, external_uid: str,
                     display_name: str = "") -> None:
        """Insert the (system, uid) mapping for an existing agent_user (additional bind)."""
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO identity_map_b(agent_user_id,system,external_uid,display_name,created_at) "
                "VALUES(?,?,?,?,?)",
                agent_user_id, system, external_uid, display_name, clock.now())

    async def display_name(self, agent_user_id: str) -> str:
        """Best-effort display name from any of this user's mappings ('' when unknown)."""
        r = await db.fetchone(
            self.conn,
            "SELECT display_name FROM identity_map_b WHERE agent_user_id=? AND display_name<>'' "
            "ORDER BY created_at LIMIT 1", (agent_user_id,))
        return r["display_name"] if r else ""

    # --- oauth tickets (one-shot flow records, docs/10 §5) ----------------------

    async def create_ticket(self, kind: str, system: str, bind_state: str | None = None,
                            agent_user_id: str | None = None) -> str:
        """Returns the raw ticket. For reauth it doubles as the one-time link token."""
        raw = "bst_" + secrets.token_urlsafe(24)
        now = clock.now()
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO oauth_tickets(ticket_hash,kind,system,bind_state,agent_user_id,created_at,expires_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (sha(raw), kind, system, bind_state, agent_user_id, now, now + self.s.ticket_ttl))
        return raw

    async def get_ticket(self, raw: str):
        return await db.fetchone(self.conn, "SELECT * FROM oauth_tickets WHERE ticket_hash=?", (sha(raw),))

    async def attach_nonce(self, raw: str, nonce: str) -> bool:
        """First visit only: a second visit to the same ticket is rejected."""
        async with db.tx(self.conn):
            cur = await self.conn.execute(
                "UPDATE oauth_tickets SET nonce_hash=? WHERE ticket_hash=? AND nonce_hash IS NULL "
                "AND used_at IS NULL AND expires_at>?", (sha(nonce), sha(raw), clock.now()))
            try:
                return cur.rowcount == 1
            finally:
                await cur.close()

    async def consume_ticket(self, raw: str, nonce: str):
        """Atomically validate and mark used. Returns the row, or None if invalid."""
        now = clock.now()
        async with db.tx(self.conn):
            row = await self.get_ticket(raw)
            if (not row or row["used_at"] is not None or row["expires_at"] <= now
                    or not row["nonce_hash"] or not secrets.compare_digest(row["nonce_hash"], sha(nonce))):
                return None
            await db.run(self.conn, "UPDATE oauth_tickets SET used_at=? WHERE ticket_hash=?", (now, sha(raw)))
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

    async def clear_notice(self, agent_user_id: str, kind: str) -> None:
        """Drop the rate-limit record so the next trigger re-notifies immediately.
        Used when an OAuth flow ends in failure: the user has no link and must not
        be locked out for notice_interval."""
        async with db.tx(self.conn):
            await db.run(self.conn, "DELETE FROM notices WHERE agent_user_id=? AND kind=?",
                         (agent_user_id, kind))
