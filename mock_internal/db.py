import asyncio
import os
from contextlib import asynccontextmanager

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS departments(id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(
  uid TEXT PRIMARY KEY, name TEXT NOT NULL, department_id TEXT NOT NULL REFERENCES departments(id),
  manager_uid TEXT, roles_json TEXT NOT NULL DEFAULT '["employee"]',
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled')),
  password_hash TEXT NOT NULL, created_at REAL NOT NULL,
  system TEXT NOT NULL, emp_no TEXT);
CREATE TABLE IF NOT EXISTS hr_profiles(
  emp_no TEXT PRIMARY KEY, position TEXT NOT NULL DEFAULT '', hire_date TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS oauth_clients(
  client_id TEXT PRIMARY KEY, client_secret_hash TEXT NOT NULL, redirect_uris_json TEXT NOT NULL, name TEXT NOT NULL,
  system TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auth_codes(
  code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, uid TEXT NOT NULL, redirect_uri TEXT NOT NULL,
  scope TEXT NOT NULL, expires_at REAL NOT NULL, used_at REAL, system TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tokens(
  token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('access','refresh')),
  uid TEXT NOT NULL, client_id TEXT NOT NULL, scope TEXT NOT NULL, expires_at REAL NOT NULL,
  revoked_at REAL, chain_id TEXT NOT NULL, created_at REAL NOT NULL, system TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_tokens_uid ON tokens(uid);
CREATE INDEX IF NOT EXISTS idx_tokens_chain ON tokens(chain_id);
CREATE TABLE IF NOT EXISTS sessions(
  sid_hash TEXT PRIMARY KEY, uid TEXT NOT NULL, csrf TEXT NOT NULL, expires_at REAL NOT NULL, system TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, type TEXT NOT NULL, title TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '', amount REAL, applicant_uid TEXT NOT NULL, approver_uid TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_appr_approver ON approvals(approver_uid, status);
CREATE INDEX IF NOT EXISTS idx_appr_applicant ON approvals(applicant_uid);
CREATE TABLE IF NOT EXISTS approval_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT, approval_id TEXT NOT NULL, version INTEGER NOT NULL,
  action TEXT NOT NULL, actor_uid TEXT NOT NULL, comment TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS idempotency_keys(
  key TEXT NOT NULL, uid TEXT NOT NULL, response_json TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(uid, key));
-- Long-running tasks (docs/12 §7): the mock's external job capability source.
-- notified/notify_attempts track the webhook-callback push (docs/12 §7.4):
-- the callback worker is a no-op when MOCK_JOBS_WEBHOOK_URL is unset (poll
-- mode relies on lazy settlement at GET time instead).
CREATE TABLE IF NOT EXISTS tasks(
  task_id TEXT PRIMARY KEY, kind TEXT NOT NULL, args_json TEXT NOT NULL,
  client_job_id TEXT,  -- submitter's correlation id, echoed back on status/callback (docs/12 §7.4)
  applicant_uid TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running'
    CHECK(status IN ('running','succeeded','failed')),
  result_json TEXT, error TEXT, finish_at REAL NOT NULL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  notified INTEGER NOT NULL DEFAULT 0, notify_attempts INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_tasks_applicant ON tasks(applicant_uid, status);
CREATE TABLE IF NOT EXISTS documents(
  doc_id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL, owner_uid TEXT,
  visibility TEXT NOT NULL CHECK(visibility IN ('all','department','role','private')),
  department_id TEXT, role TEXT, status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
  updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS chunks(
  chunk_id TEXT PRIMARY KEY, doc_id TEXT NOT NULL, seq INTEGER NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(tokens, chunk_id UNINDEXED, tokenize='unicode61');
CREATE TABLE IF NOT EXISTS event_outbox(
  event_id TEXT PRIMARY KEY, type TEXT NOT NULL, data_json TEXT NOT NULL, system TEXT NOT NULL DEFAULT 'oa',
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL, last_error TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_outbox_due ON event_outbox(status, next_attempt_at);
"""


async def connect(path: str) -> aiosqlite.Connection:
    # autocommit mode; transactions are explicit via tx()
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = await aiosqlite.connect(path, isolation_level=None)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA foreign_keys=ON")
    return conn


async def init_db(path: str) -> None:
    conn = await connect(path)
    try:
        await conn.executescript(SCHEMA)
        # In-place upgrades for databases created before a column was added.
        cols = {r["name"] for r in await fetchall(conn, "PRAGMA table_info(tasks)")}
        if cols and "notified" not in cols:
            await conn.execute("ALTER TABLE tasks ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
        if cols and "notify_attempts" not in cols:
            await conn.execute("ALTER TABLE tasks ADD COLUMN notify_attempts INTEGER NOT NULL DEFAULT 0")
        if cols and "client_job_id" not in cols:
            await conn.execute("ALTER TABLE tasks ADD COLUMN client_job_id TEXT")
        # Created after the ALTERs above: on pre-migration databases the tasks
        # table exists without these columns, so the index cannot live in SCHEMA.
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_notify "
                           "ON tasks(status, notified, finish_at)")
    finally:
        await conn.close()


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