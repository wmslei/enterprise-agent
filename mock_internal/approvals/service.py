"""Approval service: state machine, versions, visibility (docs/01 §5)."""

import json
import sqlite3

from common import clock
from common.errors import ApiError
from mock_internal import db
from mock_internal.auth.deps import Principal
from mock_internal.events import outbox

TYPES = ("purchase", "expense", "leave")


def _to_dict(conn: sqlite3.Connection, row: sqlite3.Row, with_history: bool = False) -> dict:
    applicant = conn.execute(
        "SELECT u.name, d.name AS dept FROM users u JOIN departments d ON d.id=u.department_id WHERE u.uid=?",
        (row["applicant_uid"],),
    ).fetchone()
    out = {
        "id": row["id"],
        "type": row["type"],
        "title": row["title"],
        "reason": row["reason"],
        "amount": row["amount"],
        "applicant_uid": row["applicant_uid"],
        "applicant_name": applicant["name"] if applicant else None,
        "applicant_department": applicant["dept"] if applicant else None,
        "approver_uid": row["approver_uid"],
        "status": row["status"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if with_history:
        hist = conn.execute(
            "SELECT version,action,actor_uid,comment,created_at FROM approval_history WHERE approval_id=? ORDER BY id",
            (row["id"],),
        ).fetchall()
        out["history"] = [dict(h) for h in hist]
    return out


def _history(conn, approval_id, version, action, actor, comment=None):
    conn.execute(
        "INSERT INTO approval_history(approval_id,version,action,actor_uid,comment,created_at) VALUES(?,?,?,?,?,?)",
        (approval_id, version, action, actor, comment, clock.now()),
    )


def _get_visible(conn: sqlite3.Connection, p: Principal, approval_id: str) -> sqlite3.Row:
    """Visible = applicant or approver; everything else is reported as not found."""
    row = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    if not row or p.uid not in (row["applicant_uid"], row["approver_uid"]):
        raise ApiError(404, "not_found", "approval not found")
    return row


def create(conn: sqlite3.Connection, p: Principal, type_: str, title: str, reason: str, amount: float | None) -> dict:
    if type_ not in TYPES:
        raise ApiError(422, "validation_error", "unknown approval type")
    applicant = conn.execute("SELECT manager_uid FROM users WHERE uid=?", (p.uid,)).fetchone()
    approver = applicant["manager_uid"] if applicant else None
    if not approver:
        raise ApiError(422, "validation_error", "applicant has no manager", {"reason": "no_manager"})
    if approver == p.uid:
        raise ApiError(422, "validation_error", "self approval is not allowed", {"reason": "self_approval"})
    now = clock.now()
    with db.tx(conn):
        cur = conn.execute(
            "INSERT INTO approvals(type,title,reason,amount,applicant_uid,approver_uid,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (type_, title, reason, amount, p.uid, approver, now, now),
        )
        approval_id = f"ap_{1000 + cur.lastrowid}"
        conn.execute("UPDATE approvals SET id=? WHERE seq=?", (approval_id, cur.lastrowid))
        _history(conn, approval_id, 1, "create", p.uid)
        outbox.enqueue(
            conn,
            "approval.created",
            {"approval_id": approval_id, "version": 1, "approver_uid": approver, "applicant_uid": p.uid},
        )
        row = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        return _to_dict(conn, row)


def get(conn: sqlite3.Connection, p: Principal, approval_id: str) -> dict:
    return _to_dict(conn, _get_visible(conn, p, approval_id), with_history=True)


def list_(
    conn: sqlite3.Connection, p: Principal, role: str, status: str | None, limit: int, cursor: int | None
) -> dict:
    col = {"approver": "approver_uid", "applicant": "applicant_uid"}.get(role)
    if not col:
        raise ApiError(422, "validation_error", "role must be approver or applicant")
    sql, args = f"SELECT * FROM approvals WHERE {col}=?", [p.uid]
    if status:
        sql += " AND status=?"
        args.append(status)
    if cursor:
        sql += " AND seq<?"
        args.append(cursor)
    sql += " ORDER BY seq DESC LIMIT ?"
    args.append(limit + 1)
    rows = conn.execute(sql, args).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [_to_dict(conn, r) for r in rows],
        "next_cursor": rows[-1]["seq"] if more else None,
    }


def edit(
    conn: sqlite3.Connection, p: Principal, approval_id: str, *, title=None, reason=None, amount=None
) -> dict:
    with db.tx(conn):
        row = _get_visible(conn, p, approval_id)
        if row["applicant_uid"] != p.uid:
            raise ApiError(403, "forbidden", "only the applicant can edit")
        if row["status"] != "pending":
            raise ApiError(409, "conflict", "approval is not pending")
        version = row["version"] + 1
        conn.execute(
            "UPDATE approvals SET title=?, reason=?, amount=?, version=?, updated_at=? WHERE id=?",
            (
                title if title is not None else row["title"],
                reason if reason is not None else row["reason"],
                amount if amount is not None else row["amount"],
                version,
                clock.now(),
                approval_id,
            ),
        )
        _history(conn, approval_id, version, "edit", p.uid)
        outbox.enqueue(
            conn,
            "approval.changed",
            {"approval_id": approval_id, "version": version, "status": "pending", "operator_uid": p.uid},
        )
        return _to_dict(conn, conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone())


def _transition(conn, approval_id: str, row, new_status: str, action: str, actor: str, comment=None) -> dict:
    version = row["version"] + 1
    conn.execute(
        "UPDATE approvals SET status=?, version=?, updated_at=? WHERE id=?",
        (new_status, version, clock.now(), approval_id),
    )
    _history(conn, approval_id, version, action, actor, comment)
    outbox.enqueue(
        conn,
        "approval.changed",
        {"approval_id": approval_id, "version": version, "status": new_status, "operator_uid": actor},
    )
    return _to_dict(conn, conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone())


def withdraw(conn: sqlite3.Connection, p: Principal, approval_id: str) -> dict:
    with db.tx(conn):
        row = _get_visible(conn, p, approval_id)
        if row["applicant_uid"] != p.uid:
            raise ApiError(403, "forbidden", "only the applicant can withdraw")
        if row["status"] != "pending":
            raise ApiError(409, "conflict", "approval is not pending")
        return _transition(conn, approval_id, row, "withdrawn", "withdraw", p.uid)


def decide(
    conn: sqlite3.Connection,
    p: Principal,
    approval_id: str,
    decision: str,
    version: int,
    comment: str | None,
    idempotency_key: str,
) -> dict:
    """Fixed check order, all in one transaction (docs/01 §5.3.1)."""
    if decision not in ("approve", "reject"):
        raise ApiError(422, "validation_error", "decision must be approve or reject")
    with db.tx(conn):
        row = _get_visible(conn, p, approval_id)  # 2: invisible -> 404
        if row["approver_uid"] != p.uid:  # 3
            raise ApiError(403, "forbidden", "only the designated approver can decide")
        prev = conn.execute(
            "SELECT response_json FROM idempotency_keys WHERE uid=? AND key=?", (p.uid, idempotency_key)
        ).fetchone()
        if prev:  # 4
            return json.loads(prev["response_json"])
        if row["status"] != "pending":  # 5
            raise ApiError(409, "conflict", "approval is not pending", {"status": row["status"]})
        if version != row["version"]:  # 6
            raise ApiError(409, "version_conflict", "approval changed", {"current_version": row["version"]})
        result = _transition(  # 7
            conn, approval_id, row, "approved" if decision == "approve" else "rejected", decision, p.uid, comment
        )
        conn.execute(
            "INSERT INTO idempotency_keys(key,uid,response_json,created_at) VALUES(?,?,?,?)",
            (idempotency_key, p.uid, json.dumps(result), clock.now()),
        )
        return result
