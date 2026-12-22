"""Users and departments service + /api/me."""

import json
import sqlite3

import aiosqlite
from fastapi import APIRouter, Depends

from common import clock
from common.errors import ApiError
from common.ids import new_id
from mock_internal import db
from mock_internal.auth import tokens
from mock_internal.auth.deps import Principal, get_conn, principal_dep
from mock_internal.auth.passwords import hash_password
from mock_internal.events import outbox

ROLES = ("employee", "manager", "finance", "hr", "admin")


async def principal_for_uid(conn: aiosqlite.Connection, uid: str) -> Principal:
    """Build a Principal for server-side (admin) actions on behalf of a user."""
    u = await db.fetchone(conn, "SELECT * FROM users WHERE uid=? AND status='active'", uid)
    if not u:
        raise ApiError(404, "not_found", "user not found or disabled")
    return Principal(u["uid"], u["name"], u["department_id"], frozenset(json.loads(u["roles_json"])), frozenset(), u["system"])


async def create_department(conn: aiosqlite.Connection, name: str, dept_id: str | None = None) -> str:
    dept_id = dept_id or new_id("dept")
    async with db.tx(conn):
        await db.run(conn, "INSERT INTO departments(id,name) VALUES(?,?)", dept_id, name)
    return dept_id


async def create_user(
    conn: aiosqlite.Connection,
    uid: str,
    name: str,
    department_id: str,
    password: str,
    roles: list[str] | None = None,
    manager_uid: str | None = None,
    status: str = "active",
    system: str = "oa",
    emp_no: str | None = None,
) -> None:
    roles = roles or ["employee"]
    if any(r not in ROLES for r in roles):
        raise ApiError(422, "validation_error", "unknown role")
    pw = hash_password(password)
    try:
        async with db.tx(conn):
            await db.run(
                conn,
                "INSERT INTO users(uid,name,department_id,manager_uid,roles_json,status,password_hash,created_at,"
                "system,emp_no) VALUES(?,?,?,?,?,?,?,?,?,?)",
                uid, name, department_id, manager_uid or None, json.dumps(roles), status, pw, clock.now(),
                system, emp_no,
            )
    except sqlite3.IntegrityError as e:
        raise ApiError(409, "conflict", f"cannot create user: {e}") from e


async def update_user(
    conn: aiosqlite.Connection, uid: str, *, name: str, department_id: str, manager_uid: str | None, roles: list[str]
) -> None:
    if any(r not in ROLES for r in roles):
        raise ApiError(422, "validation_error", "unknown role")
    async with db.tx(conn):
        n = await db.run(
            conn,
            "UPDATE users SET name=?, department_id=?, manager_uid=?, roles_json=? WHERE uid=?",
            name, department_id, manager_uid or None, json.dumps(roles), uid,
        )
        if n == 0:
            raise ApiError(404, "not_found", "user not found")


async def set_status(conn: aiosqlite.Connection, uid: str, status: str) -> None:
    """Disable/enable in one transaction: status, token revocation, outbox event (docs/01 §4.4)."""
    async with db.tx(conn):
        n = await db.run(conn, "UPDATE users SET status=? WHERE uid=? AND status!=?", status, uid, status)
        if n == 0:
            if not await db.fetchone(conn, "SELECT 1 AS x FROM users WHERE uid=?", uid):
                raise ApiError(404, "not_found", "user not found")
            return
        if status == "disabled":
            await tokens.revoke_user(conn, uid)
            await db.run(conn, "DELETE FROM sessions WHERE uid=?", uid)
            row = await db.fetchone(conn, "SELECT system FROM users WHERE uid=?", uid)
            await outbox.enqueue(conn, "user.disabled", {"uid": uid}, row["system"])
        else:
            row = await db.fetchone(conn, "SELECT system FROM users WHERE uid=?", uid)
            await outbox.enqueue(conn, "user.enabled", {"uid": uid}, row["system"])


async def reset_password(conn: aiosqlite.Connection, uid: str, password: str) -> None:
    pw = hash_password(password)
    async with db.tx(conn):
        n = await db.run(conn, "UPDATE users SET password_hash=? WHERE uid=?", pw, uid)
        if n == 0:
            raise ApiError(404, "not_found", "user not found")
        await tokens.revoke_user(conn, uid)
        await db.run(conn, "DELETE FROM sessions WHERE uid=?", uid)


def build_router(system: str) -> APIRouter:
    """/{system}/api/me — returns this system's account plus the shared emp_no (docs/10 §4.2)."""
    r = APIRouter()

    @r.get("/api/me")
    async def me(p: Principal = Depends(principal_dep("profile", system=system)), conn: aiosqlite.Connection = Depends(get_conn)):
        row = await db.fetchone(
            conn,
            "SELECT u.uid,u.name,u.status,u.department_id,u.emp_no,d.name AS department FROM users u "
            "JOIN departments d ON d.id=u.department_id WHERE u.uid=?",
            p.uid,
        )
        return {
            "uid": row["uid"],
            "name": row["name"],
            "department": row["department"],
            "department_id": row["department_id"],
            "roles": sorted(p.roles),
            "status": row["status"],
            "emp_no": row["emp_no"],
            "system": system,
        }

    return r