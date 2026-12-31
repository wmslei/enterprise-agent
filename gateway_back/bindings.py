"""Mapping A + agent_user registry (docs/13 §6). agent_user_id is minted and
held only here; gateway-front and agent_core never derive it."""

import logging
import sqlite3

from gateway_back import db
from common import clock
from common.errors import ApiError
from common.ids import new_id

log = logging.getLogger("gateway_back")


# --- channel_bindings ------------------------------------------------------------

async def get_active(conn, channel: str, channel_user_id: str):
    return await db.fetchone(
        conn,
        "SELECT * FROM channel_bindings WHERE channel=? AND channel_user_id=? AND status='active'",
        (channel, channel_user_id))


async def list_active(conn, agent_user_id: str) -> list:
    return await db.fetchall(
        conn,
        "SELECT * FROM channel_bindings WHERE agent_user_id=? AND status='active' ORDER BY priority, id",
        (agent_user_id,))


async def next_priority(conn, agent_user_id: str) -> int:
    row = await db.fetchone(
        conn, "SELECT MAX(priority) p FROM channel_bindings WHERE agent_user_id=?", (agent_user_id,))
    return 0 if row["p"] is None else row["p"] + 1


async def create(conn, channel: str, channel_user_id: str, agent_user_id: str, display_name: str = "",
                 system: str | None = None, tenant_id: str = "default"):
    async with db.tx(conn):
        priority = await next_priority(conn, agent_user_id)
        cur = await conn.execute(
            "INSERT INTO channel_bindings(channel,channel_user_id,agent_user_id,display_name,priority,system,"
            "created_at,tenant_id) VALUES(?,?,?,?,?,?,?,?)",
            (channel, channel_user_id, agent_user_id, display_name, priority, system, clock.now(),
             tenant_id))
        return cur.lastrowid


async def count_active(conn, agent_user_id: str) -> int:
    row = await db.fetchone(
        conn, "SELECT COUNT(*) n FROM channel_bindings WHERE agent_user_id=? AND status='active'",
        (agent_user_id,))
    return row["n"]


async def unbind_one(conn, channel: str, channel_user_id: str) -> bool:
    """Deactivate one channel identity's binding."""
    async with db.tx(conn):
        row = await db.fetchone(
            conn,
            "SELECT id FROM channel_bindings WHERE channel=? AND channel_user_id=? AND status='active'",
            (channel, channel_user_id))
        if not row:
            return False
        await db.run(
            conn, "UPDATE channel_bindings SET status='unbound', unbound_at=? WHERE id=?",
            clock.now(), row["id"])
        return True


async def unbind_all(conn, agent_user_id: str) -> int:
    rows = await db.fetchall(
        conn, "SELECT channel, channel_user_id FROM channel_bindings WHERE agent_user_id=? AND status='active'",
        (agent_user_id,))
    for r in rows:
        await unbind_one(conn, r["channel"], r["channel_user_id"])
    return len(rows)


# --- agent_users ------------------------------------------------------------------

async def get_user(conn, agent_user_id: str):
    return await db.fetchone(conn, "SELECT * FROM agent_users WHERE agent_user_id=?", (agent_user_id,))


async def user_status(conn, agent_user_id: str) -> str | None:
    r = await get_user(conn, agent_user_id)
    return r["status"] if r else None


async def set_status(conn, agent_user_id: str, status: str, reason: str = "") -> None:
    async with db.tx(conn):
        if status == "disabled":
            await db.run(conn, "UPDATE agent_users SET status='disabled', disabled_at=? WHERE agent_user_id=?",
                         clock.now(), agent_user_id)
        else:
            await db.run(conn, "UPDATE agent_users SET status='active', disabled_at=NULL WHERE agent_user_id=?",
                         (agent_user_id,))
    log.info("agent_user %s -> %s (%s)", agent_user_id, status, reason or "-")


async def find_or_create_by_emp_no(conn, emp_no: str, display_name: str,
                                   tenant_id: str = "default") -> str:
    """Resolve the agent_user for an internal account's emp_no (docs/13 §6 case a).

    An emp_no hit reuses the user (cross-channel merge); otherwise a new active
    agent_user is minted. A concurrent creation colliding on the unique index
    re-looks-up and reuses.

    Cross-tenant guard (docs/14 §2/§5): an emp_no already owned by another
    tenant cannot bind here — the account belongs to that company, not this one.
    """
    row = await db.fetchone(
        conn, "SELECT agent_user_id, tenant_id FROM agent_users WHERE emp_no=? AND emp_no<>''", (emp_no,))
    if row:
        if row["tenant_id"] != tenant_id:
            raise ApiError(409, "tenant_mismatch", "该内部账号属于其他企业，无法绑定到当前渠道。")
        return row["agent_user_id"]
    agent_user_id = new_id("u")
    try:
        async with db.tx(conn):
            await db.run(
                conn,
                "INSERT INTO agent_users(agent_user_id,display_name,status,created_at,emp_no,tenant_id) "
                "VALUES(?,?,'active',?,?,?)",
                agent_user_id, display_name, clock.now(), emp_no, tenant_id)
    except sqlite3.IntegrityError:
        row = await db.fetchone(
            conn, "SELECT agent_user_id, tenant_id FROM agent_users WHERE emp_no=? AND emp_no<>''", (emp_no,))
        if row:
            if row["tenant_id"] != tenant_id:
                raise ApiError(409, "tenant_mismatch", "该内部账号属于其他企业，无法绑定到当前渠道。")
            return row["agent_user_id"]
        raise
    log.info("agent_user %s created for emp_no %s (tenant %s)", agent_user_id, emp_no, tenant_id)
    return agent_user_id