import asyncio
import os
from contextlib import asynccontextmanager

import aiosqlite

# All code runs on one asyncio event loop. tx blocks are serialized with a
# per-connection lock; nesting within the same task joins the outer transaction.

SCHEMA = """
-- Identity, vault and OAuth (docs/08 §3: migrated from agent_core)
CREATE TABLE IF NOT EXISTS agent_users(
  agent_user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled')),
  created_at REAL NOT NULL, disabled_at REAL, emp_no TEXT);
-- emp_no is the cross-system merge key (docs/10 §5); partial unique keeps NULLs free
CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_users_emp_no ON agent_users(emp_no)
  WHERE emp_no IS NOT NULL AND emp_no <> '';
CREATE TABLE IF NOT EXISTS identity_map_b(
  agent_user_id TEXT NOT NULL, system TEXT NOT NULL, external_uid TEXT NOT NULL, created_at REAL NOT NULL,
  UNIQUE(system, external_uid), UNIQUE(agent_user_id, system));
CREATE TABLE IF NOT EXISTS vault_tokens(
  agent_user_id TEXT NOT NULL, system TEXT NOT NULL, access_token_enc BLOB, refresh_token_enc BLOB,
  access_expires_at REAL, scope TEXT, status TEXT NOT NULL CHECK(status IN ('pending_bind','active','revoked')),
  created_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY(agent_user_id, system));
-- One-shot OAuth flow tickets (renamed from bind_sessions, docs/10 §5): kind + system
CREATE TABLE IF NOT EXISTS oauth_tickets(
  ticket_hash TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('bind','reauth')),
  system TEXT NOT NULL, bind_state TEXT, agent_user_id TEXT, nonce_hash TEXT, created_at REAL NOT NULL,
  expires_at REAL NOT NULL, used_at REAL);
-- agent_user <-> session mapping (v1: one session per user; schema allows more later)
CREATE TABLE IF NOT EXISTS user_sessions(
  agent_user_id TEXT PRIMARY KEY, session_id TEXT NOT NULL UNIQUE,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
-- Reconcile cursors for agent event replay (docs/05 §5.5; consumed in Phase C)
CREATE TABLE IF NOT EXISTS reconcile_cursors(
  session_id TEXT PRIMARY KEY, last_run_id TEXT, last_seq INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, event_id TEXT NOT NULL, type TEXT NOT NULL,
  agent_user_id TEXT, run_id TEXT, session_id TEXT, payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','processing','done','failed','ignored')),
  received_at REAL NOT NULL, processed_at REAL, error TEXT);
CREATE INDEX IF NOT EXISTS idx_inbox_event ON inbox(source, event_id);
CREATE INDEX IF NOT EXISTS idx_inbox_user ON inbox(agent_user_id, status, id);
CREATE TABLE IF NOT EXISTS pending_actions(
  token_hash TEXT PRIMARY KEY, agent_user_id TEXT NOT NULL, type TEXT NOT NULL, target TEXT NOT NULL,
  params_json TEXT NOT NULL, params_hash TEXT NOT NULL, source_version INTEGER, allowed_actions_json TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending','executing','executed','failed','expired','cancelled','superseded')),
  message_ref TEXT, card_msg_id TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL, consumed_at REAL,
  attempts INTEGER NOT NULL DEFAULT 0, result_json TEXT, origin TEXT NOT NULL, chosen_action TEXT);
CREATE INDEX IF NOT EXISTS idx_pa_user ON pending_actions(agent_user_id, type, target, status);
CREATE TABLE IF NOT EXISTS message_records(
  message_ref TEXT PRIMARY KEY, msg_id TEXT NOT NULL UNIQUE, agent_user_id TEXT NOT NULL, last_seq INTEGER NOT NULL,
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS outbox(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, msg_id TEXT NOT NULL UNIQUE, agent_user_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('send','update')), payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL, last_error TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_outbox_user ON outbox(agent_user_id, status, seq);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, agent_user_id TEXT, actor TEXT NOT NULL,
  action TEXT NOT NULL, target TEXT, detail_json TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notices(agent_user_id TEXT NOT NULL, kind TEXT NOT NULL, last_at REAL NOT NULL,
  PRIMARY KEY(agent_user_id, kind));
CREATE TABLE IF NOT EXISTS usage_records(
  event_id TEXT PRIMARY KEY,
  agent_user_id TEXT NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  run_id TEXT NOT NULL DEFAULT '',
  day TEXT NOT NULL,
  model TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  llm_calls INTEGER NOT NULL DEFAULT 0,
  tool_calls INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_usage_user_day ON usage_records(agent_user_id, day);
"""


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


# Additive column migrations for DBs created before a column was introduced
# (CREATE TABLE IF NOT EXISTS does not touch existing tables).
_ADDED_COLUMNS = {
    "inbox": {"run_id": "TEXT", "session_id": "TEXT"},  # event attribution (docs/08 §3)
    "usage_records": {"run_id": "TEXT NOT NULL DEFAULT ''"},
}


async def _migrate(conn: aiosqlite.Connection) -> None:
    for table, columns in _ADDED_COLUMNS.items():
        rows = await conn.execute_fetchall(f"PRAGMA table_info({table})")
        have = {r[1] for r in rows}
        for name, decl in columns.items():
            if name not in have:
                await conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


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
