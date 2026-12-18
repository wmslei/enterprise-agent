"""Users and departments service + /api/me."""

import json
import sqlite3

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
router = APIRouter()


def principal_for_uid(conn: sqlite3.Connection, uid: str) -> Principal:
    """Build a Principal for server-side (admin) actions on behalf of a user."""
    u = conn.execute("SELECT * FROM users WHERE uid=? AND status='active'", (uid,)).fetchone()
    if not u:
        raise ApiError(404, "not_found", "user not found or disabled")
    return Principal(u["uid"], u["name"], u["department_id"], frozenset(json.loads(u["roles_json"])), frozenset())


def create_department(conn: sqlite3.Connection, name: str, dept_id: str | None = None) -> str:
    dept_id = dept_id or new_id("dept")
    with db.tx(conn):
        conn.execute("INSERT INTO departments(id,name) VALUES(?,?)", (dept_id, name))
    return dept_id


def create_user(
    conn: sqlite3.Connection,
    uid: str,
    name: str,
    department_id: str,
    password: str,
    roles: list[str] | None = None,
    manager_uid: str | None = None,
    status: str = "active",
) -> None:
    roles = roles or ["employee"]
    if any(r not in ROLES for r in roles):
        raise ApiError(422, "validation_error", "unknown role")
    pw = hash_password(password)
    try:
        with db.tx(conn):
            conn.execute(
                "INSERT INTO users(uid,name,department_id,manager_uid,roles_json,status,password_hash,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (uid, name, department_id, manager_uid or None, json.dumps(roles), status, pw, clock.now()),
            )
    except sqlite3.IntegrityError as e:
        raise ApiError(409, "conflict", f"cannot create user: {e}") from e


def update_user(
    conn: sqlite3.Connection, uid: str, *, name: str, department_id: str, manager_uid: str | None, roles: list[str]
) -> None:
    if any(r not in ROLES for r in roles):
        raise ApiError(422, "validation_error", "unknown role")
    with db.tx(conn):
        cur = conn.execute(
            "UPDATE users SET name=?, department_id=?, manager_uid=?, roles_json=? WHERE uid=?",
            (name, department_id, manager_uid or None, json.dumps(roles), uid),
        )
        if cur.rowcount == 0:
            raise ApiError(404, "not_found", "user not found")


def set_status(conn: sqlite3.Connection, uid: str, status: str) -> None:
    """Disable/enable in one transaction: status, token revocation, outbox event (docs/01 §4.4)."""
    with db.tx(conn):
        cur = conn.execute("UPDATE users SET status=? WHERE uid=? AND status!=?", (status, uid, status))
        if cur.rowcount == 0:
            if not conn.execute("SELECT 1 FROM users WHERE uid=?", (uid,)).fetchone():
                raise ApiError(404, "not_found", "user not found")
            return
        if status == "disabled":
            tokens.revoke_user(conn, uid)
            conn.execute("DELETE FROM sessions WHERE uid=?", (uid,))
            outbox.enqueue(conn, "user.disabled", {"uid": uid})
        else:
            outbox.enqueue(conn, "user.enabled", {"uid": uid})


def reset_password(conn: sqlite3.Connection, uid: str, password: str) -> None:
    pw = hash_password(password)
    with db.tx(conn):
        cur = conn.execute("UPDATE users SET password_hash=? WHERE uid=?", (pw, uid))
        if cur.rowcount == 0:
            raise ApiError(404, "not_found", "user not found")
        tokens.revoke_user(conn, uid)
        conn.execute("DELETE FROM sessions WHERE uid=?", (uid,))


@router.get("/api/me")
def me(p: Principal = Depends(principal_dep("profile")), conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute(
        "SELECT u.uid,u.name,u.status,u.department_id,d.name AS department FROM users u "
        "JOIN departments d ON d.id=u.department_id WHERE u.uid=?",
        (p.uid,),
    ).fetchone()
    return {
        "uid": row["uid"],
        "name": row["name"],
        "department": row["department"],
        "department_id": row["department_id"],
        "roles": sorted(p.roles),
        "status": row["status"],
    }
