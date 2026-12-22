import json
from collections.abc import Callable
from dataclasses import dataclass

import aiosqlite
from fastapi import Depends, Request

from common import clock
from common.errors import ApiError
from mock_internal import db
from mock_internal.auth import tokens


@dataclass(frozen=True)
class Principal:
    uid: str
    name: str
    department_id: str
    roles: frozenset[str]
    scopes: frozenset[str]
    system: str


async def get_conn(request: Request):
    conn = await db.connect(request.app.state.settings.db_path)
    try:
        yield conn
    finally:
        await conn.close()


def _invalid() -> ApiError:
    return ApiError(401, "invalid_token", "invalid or expired token", headers={"WWW-Authenticate": "Bearer"})


async def resolve_principal(conn: aiosqlite.Connection, bearer: str | None) -> Principal:
    """Resolve a bearer token on every request; nothing is cached."""
    if not bearer:
        raise _invalid()
    row = await tokens.lookup(conn, bearer, "access")
    if not row or row["revoked_at"] is not None or row["expires_at"] <= clock.now():
        raise _invalid()
    user = await db.fetchone(conn, "SELECT * FROM users WHERE uid=?", row["uid"])
    if not user or user["status"] != "active":
        raise _invalid()
    return Principal(
        uid=user["uid"],
        name=user["name"],
        department_id=user["department_id"],
        roles=frozenset(json.loads(user["roles_json"])),
        scopes=frozenset(row["scope"].split()),
        system=row["system"],
    )


def principal_dep(scope: str, system: str | None = None) -> Callable:
    async def dep(request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> Principal:
        header = request.headers.get("authorization", "")
        bearer = header[7:].strip() if header.lower().startswith("bearer ") else None
        p = await resolve_principal(conn, bearer)
        if system is not None and p.system != system:
            raise ApiError(403, "forbidden", "token issued for another system")
        if scope not in p.scopes:
            raise ApiError(403, "forbidden", f"missing scope {scope}")
        return p

    return dep