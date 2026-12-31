import asyncio
import os
from contextlib import asynccontextmanager

import aiosqlite

# All code runs on one asyncio event loop. tx blocks are serialized with a
# per-connection lock; nesting within the same task joins the outer transaction.

SCHEMA = """
-- Session store: keyed by opaque session_id; the agent never interprets it (docs/07 §2)
CREATE TABLE IF NOT EXISTS sessions(
  session_id TEXT PRIMARY KEY, summary TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS session_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('user','assistant','tool','event')),
  content_json TEXT NOT NULL, run_id TEXT, compacted INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_sm_session ON session_messages(session_id, compacted, id);

-- Run state: one run per message; run creation authority lives here (docs/07 §3)
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded',
    'failed','cancelled','interrupted')),
  input_text TEXT, context_json TEXT, idempotency_key TEXT UNIQUE,
  origin_job_id TEXT,
  steps INTEGER NOT NULL DEFAULT 0, error TEXT, started_at REAL, finished_at REAL);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id, status, run_id);

-- Background jobs (docs/12 §8.2, docs/14 T3): long-running work submitted via
-- create_job. External kinds carry out_job_id (the panel handle) and
-- `tenant_id` (the tenant whose panel handed out the handle); builtin kinds
-- have NULL out_job_id. agent_user_id is a pure pass-through carried on the
-- row (docs/13 §5.4): the tool plane needs it for the
-- X-Agent-User-Id header on poll/status calls; agent_core never reads its
-- meaning.
-- Nor does the system taxonomy: which internal system owns a kind is the
-- panel's knowledge (recoverable from kind via the panel registry), so
-- agent_core neither stores nor interprets it (docs/10 boundary).
-- Correlation: agent_core generates job_id BEFORE the external submit and
-- hands it through to the panel, which echoes it back on status responses
-- and webhook callbacks (§7.4) — the callback then correlates by primary key.
-- The fallback lookup key is (tenant_id, kind, out_job_id): the unique index
-- below keeps that triple single-row, so a tenant handing out the same
-- handle under two kinds is fine while a true duplicate fails loudly at
-- submit. Builtin rows (NULL out_job_id) are exempt by the partial index —
-- they have no external handle and never receive callbacks.
CREATE TABLE IF NOT EXISTS jobs(
  job_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  tenant_id TEXT,
  session_id TEXT NOT NULL,
  origin_run_id TEXT,
  status TEXT NOT NULL CHECK(status IN ('submitted','running','succeeded','failed','cancelled')),
  args_json TEXT NOT NULL,
  out_job_id TEXT,
  result_json TEXT,
  error TEXT,
  consecutive_errors INTEGER NOT NULL DEFAULT 0,
  agent_user_id TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL, completed_at REAL);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_session ON jobs(session_id);

-- Event stream: run_events is the replay source; event_outbox drives webhook delivery (docs/07 §4)
CREATE TABLE IF NOT EXISTS run_events(
  run_id TEXT NOT NULL, seq INTEGER NOT NULL,
  type TEXT NOT NULL, payload_json TEXT NOT NULL, ts REAL NOT NULL,
  PRIMARY KEY(run_id, seq));
CREATE TABLE IF NOT EXISTS event_outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE, run_id TEXT NOT NULL, seq INTEGER NOT NULL,
  type TEXT NOT NULL, payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL,
  last_error TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_eo_status ON event_outbox(status, id);
"""


async def _migrate(conn: aiosqlite.Connection) -> None:
    """In-place upgrades for databases created before a column was added."""
    cols = {r["name"] for r in await fetchall(conn, "PRAGMA table_info(runs)")}
    if cols and "origin_job_id" not in cols:
        await conn.execute("ALTER TABLE runs ADD COLUMN origin_job_id TEXT")
    jcols = {r["name"] for r in await fetchall(conn, "PRAGMA table_info(jobs)")}
    if jcols and "tenant_id" not in jcols:
        await conn.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT")
    if jcols and "agent_user_id" not in jcols:  # docs/13 §5.4 pass-through
        await conn.execute("ALTER TABLE jobs ADD COLUMN agent_user_id TEXT")
    # Old (server, ...) indexes must go before the column drops: SQLite refuses
    # DROP COLUMN while an index still references the column.
    await conn.execute("DROP INDEX IF EXISTS ux_jobs_server_outjob")
    await conn.execute("DROP INDEX IF EXISTS ux_jobs_server_kind_outjob")
    if "system" in jcols:  # dropped: system taxonomy stays at the panel edge
        await conn.execute("ALTER TABLE jobs DROP COLUMN system")
    if "server" in jcols:  # dropped: the job registry is gone (docs/14 T3),
        # tenant_id replaces it in the webhook lookup key
        await conn.execute("ALTER TABLE jobs DROP COLUMN server")
    # Webhook lookup key (docs/12 §7.4/§8.2, docs/14 T3): created here rather
    # than in SCHEMA so pre-existing duplicates fail loudly with a clear
    # message instead of crashing executescript mid-connection. The key
    # carries kind (one tenant may reuse a handle across kinds).
    dupes = await fetchall(
        conn, "SELECT tenant_id, kind, out_job_id, COUNT(*) c FROM jobs "
              "WHERE out_job_id IS NOT NULL GROUP BY tenant_id, kind, out_job_id HAVING c > 1")
    if dupes:
        raise RuntimeError(
            "jobs table has duplicate (tenant_id, kind, out_job_id) rows — the webhook "
            f"unique index cannot be created: "
            f"{[(d['tenant_id'], d['kind'], d['out_job_id'], d['c']) for d in dupes]}")
    await conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_tenant_kind_outjob "
                       "ON jobs(tenant_id, kind, out_job_id) WHERE out_job_id IS NOT NULL")


async def connect(path: str) -> aiosqlite.Connection:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = await aiosqlite.connect(path, isolation_level=None)  # autocommit; tx() manages transactions
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.executescript(SCHEMA)
    await _migrate(conn)
    return conn


@asynccontextmanager
async def _guard(conn: aiosqlite.Connection):
    """Serialize DB access: tx bodies hold the lock for their whole duration; others wait."""
    if getattr(conn, "_tx_owner", None) is asyncio.current_task():
        yield
        return
    lock = conn.__dict__.setdefault("_tx_lock", asyncio.Lock())
    async with lock:
        yield


def _norm(params) -> tuple:
    # Accept both db.run(conn, sql, a, b) and db.run(conn, sql, (a, b))
    if len(params) == 1 and isinstance(params[0], (list, tuple)):
        return tuple(params[0])
    return params


async def fetchone(conn: aiosqlite.Connection, sql: str, *params):
    async with _guard(conn):
        cur = await conn.execute(sql, _norm(params))
        try:
            return await cur.fetchone()
        finally:
            await cur.close()


async def fetchall(conn: aiosqlite.Connection, sql: str, *params) -> list:
    async with _guard(conn):
        cur = await conn.execute(sql, _norm(params))
        try:
            return list(await cur.fetchall())
        finally:
            await cur.close()


async def run(conn: aiosqlite.Connection, sql: str, *params) -> int:
    """Execute a write statement; returns rowcount."""
    async with _guard(conn):
        cur = await conn.execute(sql, _norm(params))
        try:
            return cur.rowcount
        finally:
            await cur.close()


@asynccontextmanager
async def tx(conn: aiosqlite.Connection):
    """Explicit transaction. Serialized across coroutines; nested use within the same task joins the outer one."""
    if getattr(conn, "_tx_owner", None) is asyncio.current_task():
        yield conn
        return
    lock = conn.__dict__.setdefault("_tx_lock", asyncio.Lock())
    async with lock:
        conn._tx_owner = asyncio.current_task()
        try:
            await conn.execute("BEGIN IMMEDIATE")
            yield conn
        except BaseException:
            await conn.execute("ROLLBACK")
            raise
        else:
            await conn.execute("COMMIT")
        finally:
            conn._tx_owner = None
