import asyncio
import os
from contextlib import asynccontextmanager

import aiosqlite

# All code runs on one asyncio event loop. tx blocks are serialized with a
# per-connection lock; nesting within the same task joins the outer transaction.

SCHEMA = """
-- Per-tenant tool/job-kind configuration (docs/14 T2, decision 5): DB-backed,
-- pre-seeded with a 'default' row derived from the built-in definitions.
CREATE TABLE IF NOT EXISTS tenants(
  tenant_id TEXT PRIMARY KEY, config_json TEXT NOT NULL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
-- Identity, vault and OAuth (docs/08 §3: migrated from agent_core).
-- Since docs/13 the agent_user lifecycle lives in gateway-back; the panel keeps
-- only mapping B, the vault, tickets, HITL state and the audit trail.
CREATE TABLE IF NOT EXISTS identity_map_b(
  agent_user_id TEXT NOT NULL, system TEXT NOT NULL, external_uid TEXT NOT NULL,
  display_name TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
  tenant_id TEXT NOT NULL DEFAULT 'default',
  UNIQUE(system, external_uid), UNIQUE(agent_user_id, system));
CREATE TABLE IF NOT EXISTS vault_tokens(
  agent_user_id TEXT NOT NULL, system TEXT NOT NULL, access_token_enc BLOB, refresh_token_enc BLOB,
  access_expires_at REAL, scope TEXT, status TEXT NOT NULL CHECK(status IN ('pending_bind','active','revoked')),
  created_at REAL NOT NULL, updated_at REAL NOT NULL, tenant_id TEXT NOT NULL DEFAULT 'default',
  PRIMARY KEY(agent_user_id, system));
-- One-shot OAuth flow tickets (renamed from bind_sessions, docs/10 §5): kind + system
CREATE TABLE IF NOT EXISTS oauth_tickets(
  ticket_hash TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('bind','reauth')),
  system TEXT NOT NULL, bind_state TEXT, agent_user_id TEXT, nonce_hash TEXT, created_at REAL NOT NULL,
  expires_at REAL NOT NULL, used_at REAL, tenant_id TEXT NOT NULL DEFAULT 'default');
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
  card_msg_id TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL, consumed_at REAL,
  attempts INTEGER NOT NULL DEFAULT 0, result_json TEXT, origin TEXT NOT NULL, chosen_action TEXT,
  tenant_id TEXT NOT NULL DEFAULT 'default');
CREATE INDEX IF NOT EXISTS idx_pa_user ON pending_actions(agent_user_id, type, target, status);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, agent_user_id TEXT, actor TEXT NOT NULL,
  action TEXT NOT NULL, target TEXT, detail_json TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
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
    # docs/14 T4: tenant attribution for the identity/vault/ticket/HITL rows.
    "identity_map_b": {"tenant_id": "TEXT NOT NULL DEFAULT 'default'"},
    "vault_tokens": {"tenant_id": "TEXT NOT NULL DEFAULT 'default'"},
    "oauth_tickets": {"tenant_id": "TEXT NOT NULL DEFAULT 'default'"},
    "pending_actions": {"tenant_id": "TEXT NOT NULL DEFAULT 'default'"},
}


async def _migrate(conn: aiosqlite.Connection) -> None:
    # notice rate-limiting moved to gateway-back (single shared limiter for
    # panel-originated and agent-event-originated notices); drop the orphan
    await conn.execute("DROP TABLE IF EXISTS notices")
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
