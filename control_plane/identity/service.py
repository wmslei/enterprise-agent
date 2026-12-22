import hashlib
import logging
import secrets
import sqlite3

import aiosqlite

from control_plane import db
from control_plane.audit import Audit
from control_plane.config import Settings
from common import clock
from common.ids import new_id

log = logging.getLogger("control_plane.identity")


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class IdentityService:
    """agent_user lifecycle and mapping B (per-system external uid <-> agent_user_id, docs/10 §5).

    The identity anchor is the B mapping: which internal-system account was authorized.
    Cross-system merge ("same person") happens via emp_no verification in the bind flow,
    never by comparing uids across systems.
    """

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

    async def by_emp_no(self, emp_no: str):
        """At most one row: emp_no carries a partial unique index (docs/10 §5)."""
        return await db.fetchone(
            self.conn, "SELECT agent_user_id FROM agent_users WHERE emp_no=? AND emp_no<>''", (emp_no,))

    # --- creation / removal ---------------------------------------------------

    async def ensure(self, system: str, external_uid: str, display_name: str,
                     emp_no: str | None = None) -> tuple[str, bool]:
        """Reuse the agent_user for this account, merge by emp_no if unseen, or create one.

        Returns (agent_user_id, created). Merge rules: docs/10 §5.1 —
        (system, uid) hit wins; else emp_no hit attaches; else create. A concurrent
        emp_no write colliding on the unique index re-looks-up and attaches.
        """
        existing = await self.by_external_uid(system, external_uid)
        if existing:
            if emp_no:
                await self.adopt_emp_no(existing, emp_no)
            return existing, False
        if emp_no:
            attached = await self._attach_by_emp_no(system, external_uid, emp_no)
            if attached:
                return attached, False
        agent_user_id = new_id("u")
        now = clock.now()
        try:
            async with db.tx(self.conn):
                await db.run(
                    self.conn,
                    "INSERT INTO agent_users(agent_user_id,display_name,status,created_at,emp_no) "
                    "VALUES(?,?,'active',?,?)",
                    agent_user_id, display_name, now, emp_no or None)
                await db.run(
                    self.conn,
                    "INSERT INTO identity_map_b(agent_user_id,system,external_uid,created_at) VALUES(?,?,?,?)",
                    agent_user_id, system, external_uid, now)
                await self.audit.write(agent_user_id, "hub", "agent_user.created", None, {"system": system})
        except sqlite3.IntegrityError:
            # concurrent first bind of the same person on another system: merge instead
            log.info("emp_no %s race during ensure; re-looking up", emp_no)
            if emp_no:
                attached = await self._attach_by_emp_no(system, external_uid, emp_no)
                if attached:
                    return attached, False
            raise
        return agent_user_id, True

    async def attach(self, system: str, agent_user_id: str, external_uid: str) -> None:
        """Insert the (system, uid) mapping for an existing agent_user (additional bind)."""
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "INSERT INTO identity_map_b(agent_user_id,system,external_uid,created_at) VALUES(?,?,?,?)",
                agent_user_id, system, external_uid, clock.now())

    async def _attach_by_emp_no(self, system: str, external_uid: str, emp_no: str) -> str | None:
        """Attach for an existing agent_user holding this emp_no (merge on first bind)."""
        row = await self.by_emp_no(emp_no)
        if not row:
            return None
        agent_user_id = row["agent_user_id"]
        await self.attach(system, agent_user_id, external_uid)
        await self.audit.write(agent_user_id, "hub", "agent_user.merged", None,
                               {"system": system, "emp_no": emp_no})
        return agent_user_id

    async def adopt_emp_no(self, agent_user_id: str, emp_no: str) -> None:
        """Fill an empty emp_no; never overwrite, never steal another user's emp_no."""
        row = await self.get(agent_user_id)
        if not row or row["emp_no"]:
            return
        try:
            async with db.tx(self.conn):
                await db.run(
                    self.conn,
                    "UPDATE agent_users SET emp_no=? WHERE agent_user_id=? AND (emp_no IS NULL OR emp_no='')",
                    emp_no, agent_user_id)
        except sqlite3.IntegrityError:
            log.info("emp_no %s already held by another agent_user; not adopting", emp_no)

    async def delete_new(self, agent_user_id: str) -> None:
        async with db.tx(self.conn):
            await db.run(self.conn, "DELETE FROM identity_map_b WHERE agent_user_id=?", (agent_user_id,))
            await db.run(self.conn, "DELETE FROM vault_tokens WHERE agent_user_id=?", (agent_user_id,))
            await db.run(self.conn, "DELETE FROM agent_users WHERE agent_user_id=?", (agent_user_id,))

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
