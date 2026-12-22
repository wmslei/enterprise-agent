"""Mapping A: channel identity <-> agent_user_id. The gateway module never
stores internal uids; agent_user_id comes from the control plane via the binding flow."""

import json

from gateway import db
from common import clock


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
                 system: str | None = None):
    async with db.tx(conn):
        priority = await next_priority(conn, agent_user_id)
        cur = await conn.execute(
            "INSERT INTO channel_bindings(channel,channel_user_id,agent_user_id,display_name,priority,system,"
            "created_at) VALUES(?,?,?,?,?,?,?)",
            (channel, channel_user_id, agent_user_id, display_name, priority, system, clock.now()))
        return cur.lastrowid


async def count_active(conn, agent_user_id: str) -> int:
    row = await db.fetchone(
        conn, "SELECT COUNT(*) n FROM channel_bindings WHERE agent_user_id=? AND status='active'",
        (agent_user_id,))
    return row["n"]


async def unbind_one(conn, channel: str, channel_user_id: str) -> bool:
    """Deactivate the binding and close the channel identity's conversation routes."""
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
        await db.run(
            conn, "DELETE FROM conversations WHERE channel=? AND channel_user_id=?",
            (channel, channel_user_id))
        return True


async def unbind_all(conn, agent_user_id: str) -> int:
    rows = await db.fetchall(
        conn, "SELECT channel, channel_user_id FROM channel_bindings WHERE agent_user_id=? AND status='active'",
        (agent_user_id,))
    for r in rows:
        await unbind_one(conn, r["channel"], r["channel_user_id"])
    return len(rows)


def conversation_metadata(row) -> dict:
    try:
        return json.loads(row["metadata_json"]) if row and row["metadata_json"] else {}
    except ValueError:
        return {}