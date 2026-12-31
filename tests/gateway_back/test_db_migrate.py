"""Regression: connecting to a pre-T4 database (usage_records without
tenant_id) must migrate the column and still build idx_usage_tenant_day —
the index cannot live inside SCHEMA because CREATE TABLE IF NOT EXISTS skips
existing tables, so the statement would run against a column that does not
exist yet (docs/14 T4)."""

import aiosqlite
import pytest

from gateway_back import db

pytestmark = pytest.mark.anyio


async def test_connect_migrates_pre_t4_usage_records(tmp_path):
    path = str(tmp_path / "old.db")
    # simulate a DB created before docs/14 T4
    async with aiosqlite.connect(path) as raw:
        await raw.execute(
            "CREATE TABLE usage_records("
            "event_id TEXT PRIMARY KEY, agent_user_id TEXT NOT NULL,"
            "session_id TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',"
            "day TEXT NOT NULL, model TEXT, input_tokens INTEGER NOT NULL DEFAULT 0,"
            "output_tokens INTEGER NOT NULL DEFAULT 0, llm_calls INTEGER NOT NULL DEFAULT 0,"
            "tool_calls INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)")
        await raw.execute("INSERT INTO usage_records(event_id, agent_user_id, day, created_at)"
                          " VALUES('e1','u1','2026-12-31',1.0)")
        await raw.commit()

    conn = await db.connect(path)
    try:
        cols = {r[1] for r in await conn.execute_fetchall("PRAGMA table_info(usage_records)")}
        assert "tenant_id" in cols
        idx = {r[1] for r in await conn.execute_fetchall("PRAGMA index_list(usage_records)")}
        assert "idx_usage_tenant_day" in idx
        row = await db.fetchone(conn, "SELECT tenant_id FROM usage_records WHERE event_id='e1'")
        assert row["tenant_id"] == "default"  # existing rows backfill to default
    finally:
        await conn.close()