import asyncio
import sqlite3

from cryptography.fernet import Fernet

from agent_core import db
from agent_core.audit import Audit
from agent_core.clients.internal import OAuthClient
from agent_core.config import Settings
from agent_core.errors import AuthorizationLost, OAuthRejected
from common import clock

SYSTEM = "internal"
EXPIRY_SKEW = 30  # treat tokens as expired slightly early


class Vault:
    """Encrypted per-user token store. Refresh is single-flighted per user."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings, oauth: OAuthClient, audit: Audit):
        self.conn = conn
        self.s = settings
        self.oauth = oauth
        self.audit = audit
        self.fernet = Fernet(settings.vault_key.encode())
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, uid: str) -> asyncio.Lock:
        return self._locks.setdefault(uid, asyncio.Lock())

    def _row(self, uid: str):
        return self.conn.execute(
            "SELECT * FROM vault_tokens WHERE agent_user_id=? AND system=?", (uid, SYSTEM)
        ).fetchone()

    def status(self, uid: str) -> str | None:
        r = self._row(uid)
        return r["status"] if r else None

    def store(self, uid: str, token: dict, status: str = "active") -> None:
        now = clock.now()
        access = self.fernet.encrypt(token["access_token"].encode())
        refresh = self.fernet.encrypt(token["refresh_token"].encode())
        with db.tx(self.conn):
            self.conn.execute(
                """INSERT INTO vault_tokens(agent_user_id,system,access_token_enc,refresh_token_enc,
                     access_expires_at,scope,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(agent_user_id,system) DO UPDATE SET access_token_enc=excluded.access_token_enc,
                     refresh_token_enc=excluded.refresh_token_enc, access_expires_at=excluded.access_expires_at,
                     scope=excluded.scope, status=excluded.status, updated_at=excluded.updated_at,
                     created_at=excluded.created_at""",
                (uid, SYSTEM, access, refresh, now + int(token.get("expires_in", 900)), token.get("scope", ""),
                 status, now, now),
            )

    def _decrypt(self, blob) -> str:
        return self.fernet.decrypt(bytes(blob)).decode()

    async def get_access_token(self, uid: str) -> str:
        r = self._row(uid)
        if not r or r["status"] != "active":
            raise AuthorizationLost(uid)
        if r["access_expires_at"] - EXPIRY_SKEW <= clock.now():
            await self.refresh(uid, stale_access=self._decrypt(r["access_token_enc"]))
            r = self._row(uid)
            if not r or r["status"] != "active":
                raise AuthorizationLost(uid)
        return self._decrypt(r["access_token_enc"])

    async def refresh(self, uid: str, stale_access: str | None = None) -> None:
        """Single-flight: if another caller already rotated the token, reuse the result."""
        async with self._lock(uid):
            r = self._row(uid)
            if not r or r["status"] != "active":
                raise AuthorizationLost(uid)
            if stale_access is not None and self._decrypt(r["access_token_enc"]) != stale_access:
                return
            try:
                token = await self.oauth.refresh(self._decrypt(r["refresh_token_enc"]))
            except OAuthRejected:
                self.revoke_local(uid, reason="refresh_rejected")
                raise AuthorizationLost(uid)
            self.store(uid, token)

    def revoke_local(self, uid: str, reason: str) -> None:
        with db.tx(self.conn):
            self.conn.execute(
                "UPDATE vault_tokens SET status='revoked', access_token_enc=NULL, refresh_token_enc=NULL, "
                "updated_at=? WHERE agent_user_id=? AND system=?", (clock.now(), uid, SYSTEM))
            self.audit.write(uid, "core", "vault.revoked", None, {"reason": reason})

    async def revoke(self, uid: str, reason: str = "authorization_lost") -> None:
        """Revoke remotely (best effort) and locally."""
        r = self._row(uid)
        if r and r["status"] == "active" and r["refresh_token_enc"]:
            try:
                await self.oauth.revoke(self._decrypt(r["refresh_token_enc"]))
            except Exception:
                pass
        self.revoke_local(uid, reason)

    def activate(self, uid: str) -> bool:
        """Promote pending_bind to active (binding confirmed, or the user's first message arrived)."""
        with db.tx(self.conn):
            cur = self.conn.execute(
                "UPDATE vault_tokens SET status='active', updated_at=? WHERE agent_user_id=? AND system=? "
                "AND status='pending_bind' AND access_token_enc IS NOT NULL", (clock.now(), uid, SYSTEM))
            return cur.rowcount == 1

    def delete(self, uid: str) -> None:
        with db.tx(self.conn):
            self.conn.execute("DELETE FROM vault_tokens WHERE agent_user_id=? AND system=?", (uid, SYSTEM))

    async def cleanup_pending(self) -> int:
        """Drop pending_bind tokens that were never confirmed."""
        rows = self.conn.execute(
            "SELECT * FROM vault_tokens WHERE status='pending_bind' AND created_at<=?",
            (clock.now() - self.s.bind_pending_ttl,)).fetchall()
        for r in rows:
            if r["refresh_token_enc"]:
                try:
                    await self.oauth.revoke(self._decrypt(r["refresh_token_enc"]))
                except Exception:
                    pass
            self.delete(r["agent_user_id"])
            self.audit.write(r["agent_user_id"], "core", "vault.pending_expired")
        return len(rows)
