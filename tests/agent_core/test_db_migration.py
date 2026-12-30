"""agent_core db migration tests: the webhook unique index (docs/12 §7.4/§8.2).

The index lives in _migrate (not SCHEMA) so pre-existing duplicate
(server, out_job_id) rows fail loudly with an actionable message instead of
crashing executescript mid-connection.
"""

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
            conn, "SELECT name FROM sqlite_master WHERE type='index' AND name='ux_jobs_server_outjob'")
        assert idx, "unique index not created on a clean database"
    finally:
        await conn.close()


async def _seed_duplicate(path, job_ids=("j1", "j2")):
    """Create the index-able state a pre-migration database would be in:
    two jobs sharing (server, out_job_id), no index."""
    conn = await db.connect(path)
    try:
        await db.run(conn, "DROP INDEX IF EXISTS ux_jobs_server_outjob")
        for jid in job_ids:
            await db.run(
                conn,
                "INSERT INTO jobs(job_id,kind,server,session_id,status,args_json,"
                "created_at,updated_at,out_job_id) "
                "VALUES(?,'media','hub','s1','running','{}',0,0,'oj_same')",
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
                "INSERT INTO jobs(job_id,kind,server,session_id,status,args_json,created_at,updated_at) "
                "VALUES(?,'subagent',NULL,'s1','running','{}',0,0)",
                jid)
        # re-running the migration must not raise
        await db._migrate(conn)
    finally:
        await conn.close()