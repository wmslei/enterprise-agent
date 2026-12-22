import secrets

import aiosqlite

from common import clock
from mock_internal import db
from mock_internal.auth.tokens import hash_token

SESSION_TTL = 8 * 3600


def cookie_name(system: str) -> str:
    # one browser session per system: logging into hr must not clobber an oa login
    return f"mi_session_{system}"


async def create(conn: aiosqlite.Connection, uid: str, system: str) -> tuple[str, str]:
    sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(16)
    await db.run(
        conn,
        "INSERT INTO sessions(sid_hash,uid,csrf,expires_at,system) VALUES(?,?,?,?,?)",
        hash_token(sid), uid, csrf, clock.now() + SESSION_TTL, system,
    )
    return sid, csrf


async def get(conn: aiosqlite.Connection, sid: str | None, system: str):
    """Session row joined with a still-active user; None otherwise."""
    if not sid:
        return None
    return await db.fetchone(
        conn,
        "SELECT s.*, u.name AS user_name, u.roles_json FROM sessions s JOIN users u ON u.uid=s.uid "
        "WHERE s.sid_hash=? AND s.system=? AND s.expires_at>? AND u.status='active'",
        hash_token(sid), system, clock.now(),
    )


async def destroy(conn: aiosqlite.Connection, sid: str | None) -> None:
    if sid:
        await db.run(conn, "DELETE FROM sessions WHERE sid_hash=?", hash_token(sid))