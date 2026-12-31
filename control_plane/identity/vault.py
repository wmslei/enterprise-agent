import asyncio

import aiosqlite
from cryptography.fernet import Fernet

from control_plane import db
from control_plane.audit import Audit
from control_plane.systems.client import OAuthClient
from control_plane.config import Settings
from control_plane.errors import AuthorizationLost, OAuthRejected
from common import clock

EXPIRY_SKEW = 30  # treat tokens as expired slightly early


class Vault:
    """Encrypted per-user token store, one row per (agent_user, system) (docs/10 §5).

    Refresh is single-flighted per (user, system).
    """

    def __init__(self, conn: aiosqlite.Connection, settings: Settings, oauth: dict[str, OAuthClient], audit: Audit):
        self.conn = conn
        self.s = settings
        self.oauth = oauth  # system key -> OAuthClient
        self.audit = audit
        self.fernet = Fernet(settings.vault_key.encode())
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _lock(self, uid: str, system: str) -> asyncio.Lock:
        return self._locks.setdefault((uid, system), asyncio.Lock())

    async def _row(self, uid: str, system: str):
        return await db.fetchone(
            self.conn,
            "SELECT * FROM vault_tokens WHERE agent_user_id=? AND system=?", (uid, system),
        )

    async def status(self, uid: str, system: str) -> str | None:
        r = await self._row(uid, system)
        return r["status"] if r else None

    async def store(self, uid: str, system: str, token: dict, status: str = "active",
                    tenant_id: str = "default") -> None:
        now = clock.now()
        access = self.fernet.encrypt(token["access_token"].encode())
        refresh = self.fernet.encrypt(token["refresh_token"].encode())
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                """INSERT INTO vault_tokens(agent_user_id,system,access_token_enc,refresh_token_enc,
                     access_expires_at,scope,status,created_at,updated_at,tenant_id) VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(agent_user_id,system) DO UPDATE SET access_token_enc=excluded.access_token_enc,
                     refresh_token_enc=excluded.refresh_token_enc, access_expires_at=excluded.access_expires_at,
                     scope=excluded.scope, status=excluded.status, updated_at=excluded.updated_at,
                     created_at=excluded.created_at""",
                uid, system, access, refresh, now + int(token.get("expires_in", 900)), token.get("scope", ""),
                status, now, now, tenant_id,
            )

    def _decrypt(self, blob) -> str:
        return self.fernet.decrypt(bytes(blob)).decode()

    async def get_access_token(self, uid: str, system: str) -> str:
        r = await self._row(uid, system)
        if not r or r["status"] != "active":
            raise AuthorizationLost(uid, system)
        if r["access_expires_at"] - EXPIRY_SKEW <= clock.now():
            await self.refresh(uid, system, stale_access=self._decrypt(r["access_token_enc"]))
            r = await self._row(uid, system)
            if not r or r["status"] != "active":
                raise AuthorizationLost(uid, system)
        return self._decrypt(r["access_token_enc"])

    async def refresh(self, uid: str, system: str, stale_access: str | None = None) -> None:
        """Single-flight: if another caller already rotated the token, reuse the result."""
        async with self._lock(uid, system):
            r = await self._row(uid, system)
            if not r or r["status"] != "active":
                raise AuthorizationLost(uid, system)
            if stale_access is not None and self._decrypt(r["access_token_enc"]) != stale_access:
                return
            try:
                token = await self.oauth[system].refresh(self._decrypt(r["refresh_token_enc"]))
            except OAuthRejected:
                await self.revoke_local(uid, system, reason="refresh_rejected")
                raise AuthorizationLost(uid, system)
            await self.store(uid, system, token)

    async def revoke_local(self, uid: str, system: str, reason: str) -> None:
        async with db.tx(self.conn):
            await db.run(
                self.conn,
                "UPDATE vault_tokens SET status='revoked', access_token_enc=NULL, refresh_token_enc=NULL, "
                "updated_at=? WHERE agent_user_id=? AND system=?", (clock.now(), uid, system))
            await self.audit.write(uid, "hub", "vault.revoked", None, {"reason": reason, "system": system})

    async def revoke(self, uid: str, system: str, reason: str = "authorization_lost") -> None:
        """Revoke remotely (best effort) and locally."""
        r = await self._row(uid, system)
        if r and r["status"] == "active" and r["refresh_token_enc"]:
            try:
                await self.oauth[system].revoke(self._decrypt(r["refresh_token_enc"]))
            except Exception:
                pass
        await self.revoke_local(uid, system, reason)

    async def revoke_all(self, uid: str, reason: str) -> None:
        """Revoke every system for this user (account disabled, docs/10 §7)."""
        rows = await db.fetchall(
            self.conn, "SELECT system FROM vault_tokens WHERE agent_user_id=?", (uid,))
        for r in rows:
            await self.revoke(uid, r["system"], reason)

    async def activate(self, uid: str, system: str) -> bool:
        """Promote pending_bind to active (binding confirmed, or the user's first message arrived)."""
        async with db.tx(self.conn):
            cur = await self.conn.execute(
                "UPDATE vault_tokens SET status='active', updated_at=? WHERE agent_user_id=? AND system=? "
                "AND status='pending_bind' AND access_token_enc IS NOT NULL", (clock.now(), uid, system))
            try:
                return cur.rowcount == 1
            finally:
                await cur.close()

    async def delete(self, uid: str, system: str) -> None:
        async with db.tx(self.conn):
            await db.run(self.conn, "DELETE FROM vault_tokens WHERE agent_user_id=? AND system=?", (uid, system))

    async def cleanup_pending(self) -> int:
        """Drop pending_bind tokens that were never confirmed."""
        rows = await db.fetchall(
            self.conn,
            "SELECT * FROM vault_tokens WHERE status='pending_bind' AND created_at<=?",
            (clock.now() - self.s.bind_pending_ttl,))
        for r in rows:
            if r["refresh_token_enc"]:
                try:
                    await self.oauth[r["system"]].revoke(self._decrypt(r["refresh_token_enc"]))
                except Exception:
                    pass
            await self.delete(r["agent_user_id"], r["system"])
            await self.audit.write(r["agent_user_id"], "hub", "vault.pending_expired", None,
                                   {"system": r["system"]})
        return len(rows)
