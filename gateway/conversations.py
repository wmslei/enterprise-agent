"""Conversation routing table: maps a channel conversation to a channel-agnostic
conversation_id that gateway-back echoes back on replies (docs/13 §4).

The front no longer stores agent_user_id: identity resolution lives in
gateway-back, and replies are routed by conversation_id or by the targets
resolved there.
"""

import json

from gateway import db
from common import clock
from common.ids import new_id


async def upsert(conn, channel: str, channel_user_id: str, conversation_ref: str,
                 scope: str, metadata: dict) -> str:
    now = clock.now()
    async with db.tx(conn):
        row = await db.fetchone(
            conn,
            "SELECT conversation_id FROM conversations WHERE channel=? AND channel_user_id=? AND conversation_ref=?",
            (channel, channel_user_id, conversation_ref))
        if row:
            await db.run(
                conn,
                "UPDATE conversations SET scope=?, metadata_json=?, last_active_at=? "
                "WHERE conversation_id=?",
                scope, json.dumps(metadata, ensure_ascii=False), now, row["conversation_id"])
            return row["conversation_id"]
        cid = new_id("c")
        await db.run(
            conn,
            "INSERT INTO conversations(conversation_id,channel,channel_user_id,conversation_ref,"
            "scope,metadata_json,created_at,last_active_at) VALUES(?,?,?,?,?,?,?,?)",
            cid, channel, channel_user_id, conversation_ref, scope,
            json.dumps(metadata, ensure_ascii=False), now, now)
        return cid


async def get(conn, conversation_id: str):
    return await db.fetchone(conn, "SELECT * FROM conversations WHERE conversation_id=?", (conversation_id,))


async def get_by_ref(conn, channel: str, channel_user_id: str, conversation_ref: str):
    return await db.fetchone(
        conn,
        "SELECT * FROM conversations WHERE channel=? AND channel_user_id=? AND conversation_ref=?",
        (channel, channel_user_id, conversation_ref))


async def purge(conn, channel: str, channel_user_id: str) -> int:
    """Drop every conversation route of one channel identity (docs/13 §5.5a:
    called by gateway-back after unbind or lifecycle disable)."""
    async with db.tx(conn):
        return await db.run(
            conn, "DELETE FROM conversations WHERE channel=? AND channel_user_id=?",
            channel, channel_user_id)