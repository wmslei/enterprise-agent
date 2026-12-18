import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass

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


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    conn = db.connect(request.app.state.settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def _invalid() -> ApiError:
    return ApiError(401, "invalid_token", "invalid or expired token", headers={"WWW-Authenticate": "Bearer"})


def resolve_principal(conn: sqlite3.Connection, bearer: str | None) -> Principal:
    """Resolve a bearer token on every request; nothing is cached."""
    if not bearer:
        raise _invalid()
    row = tokens.lookup(conn, bearer, "access")
    if not row or row["revoked_at"] is not None or row["expires_at"] <= clock.now():
        raise _invalid()
    user = conn.execute("SELECT * FROM users WHERE uid=?", (row["uid"],)).fetchone()
    if not user or user["status"] != "active":
        raise _invalid()
    return Principal(
        uid=user["uid"],
        name=user["name"],
        department_id=user["department_id"],
        roles=frozenset(json.loads(user["roles_json"])),
        scopes=frozenset(row["scope"].split()),
    )


def principal_dep(scope: str) -> Callable:
    def dep(request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> Principal:
        header = request.headers.get("authorization", "")
        bearer = header[7:].strip() if header.lower().startswith("bearer ") else None
        p = resolve_principal(conn, bearer)
        if scope not in p.scopes:
            raise ApiError(403, "forbidden", f"missing scope {scope}")
        return p

    return dep
