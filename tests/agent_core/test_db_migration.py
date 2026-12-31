"""agent_core db migration tests: the webhook unique index (docs/12 §7.4/§8.2).

The index lives in _migrate (not SCHEMA) so pre-existing duplicate
(tenant_id, kind, out_job_id) rows fail loudly with an actionable message instead
of crashing executescript mid-connection.
"""

import aiosqlite
import pytest

from agent_core import db

pytestmark = pytest.mark.anyio


async def _fresh_db(path):
    conn = await db.connect(path)
    await conn.close()


async def test_connect_creates_unique_index(tmp_path):
    path = str(tmp_path / "agent.db")
    await _fresh_db(path)
    conn = await db.connect(path)
    try:
        idx = await db.fetchall(
            conn, "SELECT name FROM sqlite_master WHERE type='index' AND name='ux_jobs_tenant_kind_outjob'")
        assert idx, "unique index not created on a clean database"
    finally:
        await conn.close()


async def _seed_duplicate(path, job_ids=("j1", "j2")):
    """Create the index-able state a pre-migration database would be in:
    two jobs sharing (tenant_id, kind, out_job_id), no index."""
    conn = await db.connect(path)
    try:
        await db.run(conn, "DROP INDEX IF EXISTS ux_jobs_tenant_kind_outjob")
        for jid in job_ids:
            await db.run(
                conn,
                "INSERT INTO jobs(job_id,kind,tenant_id,session_id,status,args_json,"
                "created_at,updated_at,out_job_id) "
                "VALUES(?,'media','default','s1','running','{}',0,0,'oj_same')",
                jid)
    finally:
        await conn.close()


async def test_connect_refuses_duplicates(tmp_path):
    path = str(tmp_path / "agent.db")
    await _fresh_db(path)
    await _seed_duplicate(path)
    with pytest.raises(RuntimeError, match="duplicate"):
        await db.connect(path)


async def test_builtins_are_exempt_from_the_index(tmp_path):
    """Builtin jobs have NULL out_job_id; the partial index must accept
    multiple such rows (SQLite unique indexes treat NULLs as distinct)."""
    path = str(tmp_path / "agent.db")
    await _fresh_db(path)
    conn = await db.connect(path)
    try:
        for jid in ("b1", "b2", "b3"):
            await db.run(
                conn,
                "INSERT INTO jobs(job_id,kind,tenant_id,session_id,status,args_json,created_at,updated_at) "
                "VALUES(?,'subagent',NULL,'s1','running','{}',0,0)",
                jid)
        # re-running the migration must not raise
        await db._migrate(conn)
    finally:
        await conn.close()


async def test_drops_server_column_with_its_index(tmp_path):
    """A pre-T3 database carries jobs.server plus ux_jobs_server_kind_outjob;
    SQLite refuses DROP COLUMN while an index still references the column, so
    the migration must drop the old indexes before dropping the column."""
    path = str(tmp_path / "old.db")
    async with aiosqlite.connect(path) as raw:
        await raw.execute(
            "CREATE TABLE jobs("
            "job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, server TEXT,"
            "session_id TEXT NOT NULL, origin_run_id TEXT,"
            "status TEXT NOT NULL, args_json TEXT NOT NULL, out_job_id TEXT,"
            "result_json TEXT, error TEXT, consecutive_errors INTEGER NOT NULL DEFAULT 0,"
            "agent_user_id TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,"
            "completed_at REAL)")
        await raw.execute(
            "CREATE UNIQUE INDEX ux_jobs_server_kind_outjob "
            "ON jobs(server, kind, out_job_id) WHERE out_job_id IS NOT NULL")
        await raw.execute(
            "INSERT INTO jobs(job_id,kind,server,session_id,status,args_json,"
            "created_at,updated_at,out_job_id) "
            "VALUES('j1','media','srv1','s1','running','{}',0,0,'oj1')")
        await raw.commit()

    conn = await db.connect(path)
    try:
        cols = {r["name"] for r in await db.fetchall(conn, "PRAGMA table_info(jobs)")}
        assert "server" not in cols
        assert "tenant_id" in cols
        idx = {r["name"] for r in await db.fetchall(
            conn, "SELECT name FROM sqlite_master WHERE type='index'")}
        assert "ux_jobs_server_kind_outjob" not in idx
        assert "ux_jobs_tenant_kind_outjob" in idx
    finally:
        await conn.close()


async def test_same_out_job_id_different_kinds_is_allowed(tmp_path):
    """The (tenant_id, kind, out_job_id) key is the whole fix: one tenant may
    hand out the same handle under two kinds without tripping the index."""
    path = str(tmp_path / "agent.db")
    await _fresh_db(path)
    conn = await db.connect(path)
    try:
        for jid, kind in (("k1", "media"), ("k2", "report")):
            await db.run(
                conn,
                "INSERT INTO jobs(job_id,kind,tenant_id,session_id,status,args_json,"
                "created_at,updated_at,out_job_id) "
                "VALUES(?,?,'default','s1','running','{}',0,0,'oj_same')",
                jid, kind)
        await db._migrate(conn)  # must not raise: kinds differ
    finally:
        await conn.close()