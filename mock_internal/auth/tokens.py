import hashlib
import secrets
import sqlite3

from common import clock

ACCESS_TTL = 15 * 60
REFRESH_TTL = 7 * 24 * 3600
CODE_TTL = 60
SCOPES = ("profile", "approvals:read", "approvals:write", "docs:read")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def issue_pair(conn: sqlite3.Connection, uid: str, client_id: str, scope: str, chain_id: str) -> dict:
    now = clock.now()
    access, refresh = new_secret(), new_secret()
    rows = [
        (hash_token(access), "access", uid, client_id, scope, now + ACCESS_TTL, chain_id, now),
        (hash_token(refresh), "refresh", uid, client_id, scope, now + REFRESH_TTL, chain_id, now),
    ]
    conn.executemany(
        "INSERT INTO tokens(token_hash,kind,uid,client_id,scope,expires_at,chain_id,created_at) VALUES(?,?,?,?,?,?,?,?)",
        rows,
    )
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL,
        "scope": scope,
    }


def lookup(conn: sqlite3.Connection, token: str, kind: str | None = None) -> sqlite3.Row | None:
    sql = "SELECT * FROM tokens WHERE token_hash=?"
    args: list = [hash_token(token)]
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    return conn.execute(sql, args).fetchone()


def revoke_chain(conn: sqlite3.Connection, chain_id: str) -> None:
    conn.execute("UPDATE tokens SET revoked_at=? WHERE chain_id=? AND revoked_at IS NULL", (clock.now(), chain_id))


def revoke_user(conn: sqlite3.Connection, uid: str) -> None:
    conn.execute("UPDATE tokens SET revoked_at=? WHERE uid=? AND revoked_at IS NULL", (clock.now(), uid))
