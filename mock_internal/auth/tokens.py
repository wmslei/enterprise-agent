import hashlib
import secrets

import aiosqlite

from common import clock
from mock_internal import db

ACCESS_TTL = 15 * 60
REFRESH_TTL = 7 * 24 * 3600
CODE_TTL = 60
# Scopes are per system (docs/10 §4.3): an hr token can never carry approvals scopes.
SCOPES = {
    "oa": ("profile", "approvals:read", "approvals:write", "docs:read", "tasks"),
    "hr": ("profile", "employees:read"),
}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_secret() -> str:
    return secrets.token_urlsafe(32)


async def issue_pair(conn: aiosqlite.Connection, uid: str, client_id: str, scope: str, chain_id: str,
                     system: str) -> dict:
    now = clock.now()
    access, refresh = new_secret(), new_secret()
    rows = [
        (hash_token(access), "access", uid, client_id, scope, now + ACCESS_TTL, chain_id, now, system),
        (hash_token(refresh), "refresh", uid, client_id, scope, now + REFRESH_TTL, chain_id, now, system),
    ]
    await conn.executemany(
        "INSERT INTO tokens(token_hash,kind,uid,client_id,scope,expires_at,chain_id,created_at,system)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        rows,
    )
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL,
        "scope": scope,
    }


async def lookup(conn: aiosqlite.Connection, token: str, kind: str | None = None):
    sql = "SELECT * FROM tokens WHERE token_hash=?"
    args: list = [hash_token(token)]
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    return await db.fetchone(conn, sql, args)


async def revoke_chain(conn: aiosqlite.Connection, chain_id: str) -> None:
    await db.run(conn, "UPDATE tokens SET revoked_at=? WHERE chain_id=? AND revoked_at IS NULL", clock.now(), chain_id)


async def revoke_user(conn: aiosqlite.Connection, uid: str) -> None:
    await db.run(conn, "UPDATE tokens SET revoked_at=? WHERE uid=? AND revoked_at IS NULL", clock.now(), uid)