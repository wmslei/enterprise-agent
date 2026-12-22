"""Approval service: state machine, versions, visibility (docs/01 §5)."""

import json

import aiosqlite

from common import clock
from common.errors import ApiError
from mock_internal import db
from mock_internal.auth.deps import Principal
from mock_internal.events import outbox

TYPES = ("purchase", "expense", "leave")


async def _to_dict(conn: aiosqlite.Connection, row: aiosqlite.Row, with_history: bool = False) -> dict:
    applicant = await db.fetchone(
        conn,
        "SELECT u.name, d.name AS dept FROM users u JOIN departments d ON d.id=u.department_id WHERE u.uid=?",
        row["applicant_uid"],
    )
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
        hist = await db.fetchall(
            conn,
            "SELECT version,action,actor_uid,comment,created_at FROM approval_history WHERE approval_id=? ORDER BY id",
            row["id"],
        )
        out["history"] = [dict(h) for h in hist]
    return out


async def _history(conn, approval_id, version, action, actor, comment=None):
    await db.run(
        conn,
        "INSERT INTO approval_history(approval_id,version,action,actor_uid,comment,created_at) VALUES(?,?,?,?,?,?)",
        approval_id, version, action, actor, comment, clock.now(),
    )


async def _get_visible(conn: aiosqlite.Connection, p: Principal, approval_id: str) -> aiosqlite.Row:
    """Visible = applicant or approver; everything else is reported as not found."""
    row = await db.fetchone(conn, "SELECT * FROM approvals WHERE id=?", approval_id)
    if not row or p.uid not in (row["applicant_uid"], row["approver_uid"]):
        raise ApiError(404, "not_found", "approval not found")
    return row


async def create(
    conn: aiosqlite.Connection, p: Principal, type_: str, title: str, reason: str, amount: float | None
) -> dict:
    if type_ not in TYPES:
        raise ApiError(422, "validation_error", "unknown approval type")
    applicant = await db.fetchone(conn, "SELECT manager_uid FROM users WHERE uid=?", p.uid)
    approver = applicant["manager_uid"] if applicant else None
    if not approver:
        raise ApiError(422, "validation_error", "applicant has no manager", {"reason": "no_manager"})
    if approver == p.uid:
        raise ApiError(422, "validation_error", "self approval is not allowed", {"reason": "self_approval"})
    now = clock.now()
    async with db.tx(conn):
        cur = await conn.execute(
            "INSERT INTO approvals(type,title,reason,amount,applicant_uid,approver_uid,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (type_, title, reason, amount, p.uid, approver, now, now),
        )
        seq = cur.lastrowid
        approval_id = f"ap_{1000 + seq}"
        await db.run(conn, "UPDATE approvals SET id=? WHERE seq=?", approval_id, seq)
        await _history(conn, approval_id, 1, "create", p.uid)
        await outbox.enqueue(
            conn,
            "approval.created",
            {"approval_id": approval_id, "version": 1, "approver_uid": approver, "applicant_uid": p.uid},
            "oa",
        )
        row = await db.fetchone(conn, "SELECT * FROM approvals WHERE id=?", approval_id)
        return await _to_dict(conn, row)


async def get(conn: aiosqlite.Connection, p: Principal, approval_id: str) -> dict:
    return await _to_dict(conn, await _get_visible(conn, p, approval_id), with_history=True)


async def list_(
    conn: aiosqlite.Connection, p: Principal, role: str, status: str | None, limit: int, cursor: int | None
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
    rows = await db.fetchall(conn, sql, args)
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [await _to_dict(conn, r) for r in rows],
        "next_cursor": rows[-1]["seq"] if more else None,
    }


async def edit(
    conn: aiosqlite.Connection, p: Principal, approval_id: str, *, title=None, reason=None, amount=None
) -> dict:
    async with db.tx(conn):
        row = await _get_visible(conn, p, approval_id)
        if row["applicant_uid"] != p.uid:
            raise ApiError(403, "forbidden", "only the applicant can edit")
        if row["status"] != "pending":
            raise ApiError(409, "conflict", "approval is not pending")
        version = row["version"] + 1
        await db.run(
            conn,
            "UPDATE approvals SET title=?, reason=?, amount=?, version=?, updated_at=? WHERE id=?",
            title if title is not None else row["title"],
            reason if reason is not None else row["reason"],
            amount if amount is not None else row["amount"],
            version,
            clock.now(),
            approval_id,
        )
        await _history(conn, approval_id, version, "edit", p.uid)
        await outbox.enqueue(
            conn,
            "approval.changed",
            {"approval_id": approval_id, "version": version, "status": "pending", "operator_uid": p.uid,
             "applicant_uid": row["applicant_uid"]},
            "oa",
        )
        fresh = await db.fetchone(conn, "SELECT * FROM approvals WHERE id=?", approval_id)
        return await _to_dict(conn, fresh)


async def _transition(conn, approval_id: str, row, new_status: str, action: str, actor: str, comment=None) -> dict:
    version = row["version"] + 1
    await db.run(
        conn, "UPDATE approvals SET status=?, version=?, updated_at=? WHERE id=?",
        new_status, version, clock.now(), approval_id,
    )
    await _history(conn, approval_id, version, action, actor, comment)
    await outbox.enqueue(
        conn,
        "approval.changed",
        {"approval_id": approval_id, "version": version, "status": new_status, "operator_uid": actor,
         "applicant_uid": row["applicant_uid"]},
        "oa",
    )
    fresh = await db.fetchone(conn, "SELECT * FROM approvals WHERE id=?", approval_id)
    return await _to_dict(conn, fresh)


async def withdraw(conn: aiosqlite.Connection, p: Principal, approval_id: str) -> dict:
    async with db.tx(conn):
        row = await _get_visible(conn, p, approval_id)
        if row["applicant_uid"] != p.uid:
            raise ApiError(403, "forbidden", "only the applicant can withdraw")
        if row["status"] != "pending":
            raise ApiError(409, "conflict", "approval is not pending")
        return await _transition(conn, approval_id, row, "withdrawn", "withdraw", p.uid)


async def decide(
    conn: aiosqlite.Connection,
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
    async with db.tx(conn):
        row = await _get_visible(conn, p, approval_id)  # 2: invisible -> 404
        if row["approver_uid"] != p.uid:  # 3
            raise ApiError(403, "forbidden", "only the designated approver can decide")
        prev = await db.fetchone(
            conn, "SELECT response_json FROM idempotency_keys WHERE uid=? AND key=?", p.uid, idempotency_key
        )
        if prev:  # 4
            return json.loads(prev["response_json"])
        if row["status"] != "pending":  # 5
            raise ApiError(409, "conflict", "approval is not pending", {"status": row["status"]})
        if version != row["version"]:  # 6
            raise ApiError(409, "version_conflict", "approval changed", {"current_version": row["version"]})
        result = await _transition(  # 7
            conn, approval_id, row, "approved" if decision == "approve" else "rejected", decision, p.uid, comment
        )
        await db.run(
            conn,
            "INSERT INTO idempotency_keys(key,uid,response_json,created_at) VALUES(?,?,?,?)",
            idempotency_key, p.uid, json.dumps(result), clock.now(),
        )
        return result