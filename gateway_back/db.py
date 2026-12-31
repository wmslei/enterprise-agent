"""gateway_back storage (docs/13 §4). Clean-slate DB: every table here is
created fresh; there are no migrations from the pre-split layout."""

import asyncio
import os
from contextlib import asynccontextmanager

import aiosqlite

SCHEMA = """
-- Agent user registry (migrated from control_plane; docs/13 §4). The gate for
-- every inbound message and action is this table's status column (docs/13 §8).
CREATE TABLE IF NOT EXISTS agent_users(
  agent_user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled')),
  created_at REAL NOT NULL, disabled_at REAL, emp_no TEXT,
  tenant_id TEXT NOT NULL DEFAULT 'default');  -- docs/14 T1: which company this user belongs to
-- emp_no is the cross-channel merge key (docs/10 §5); partial unique keeps NULLs free
CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_users_emp_no ON agent_users(emp_no)
  WHERE emp_no IS NOT NULL AND emp_no <> '';

-- Mapping A: channel identity (channel, channel_user_id) <-> agent_user_id.
-- The binding state machine lives here (docs/13 §6); gateway-front never stores
-- agent_user_id at all.
CREATE TABLE IF NOT EXISTS channel_bindings(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel TEXT NOT NULL, channel_user_id TEXT NOT NULL, agent_user_id TEXT NOT NULL,
  display_name TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL,
  system TEXT,  -- internal system authorized at bind time (docs/10 §6.2, record-only)
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','unbound')),
  created_at REAL NOT NULL, unbound_at REAL,
  tenant_id TEXT NOT NULL DEFAULT 'default');  -- docs/14 T1: tenant of the channel app that bound
CREATE UNIQUE INDEX IF NOT EXISTS uq_bindings_active
  ON channel_bindings(channel, channel_user_id) WHERE status='active';
-- one agent_user may hold only one active binding per channel (docs/10 §5.1)
CREATE UNIQUE INDEX IF NOT EXISTS uq_bindings_agent_active
  ON channel_bindings(channel, agent_user_id) WHERE status='active';
CREATE INDEX IF NOT EXISTS idx_bindings_user ON channel_bindings(agent_user_id, status, priority);

-- Binding states store only the SHA-256 hash; plaintext lives only in the link
-- sent to the user. States are minted by back (docs/13 §6); the panel stores
-- the plaintext state on its one-shot oauth ticket and echoes it back.
CREATE TABLE IF NOT EXISTS binding_states(
  state_hash TEXT PRIMARY KEY, channel TEXT NOT NULL, channel_user_id TEXT NOT NULL,
  created_at REAL NOT NULL, expires_at REAL NOT NULL, used_at REAL,
  tenant_id TEXT NOT NULL DEFAULT 'default');  -- docs/14 T1: tenant the guide was issued under
CREATE INDEX IF NOT EXISTS idx_bind_states_identity ON binding_states(channel, channel_user_id, used_at);

CREATE TABLE IF NOT EXISTS bind_throttle(
  channel TEXT NOT NULL, channel_user_id TEXT NOT NULL, window_start REAL NOT NULL,
  link_count INTEGER NOT NULL DEFAULT 0, notice_sent INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(channel, channel_user_id));

-- agent_user <-> session mapping (v1: one session per user).
CREATE TABLE IF NOT EXISTS user_sessions(
  agent_user_id TEXT PRIMARY KEY, session_id TEXT NOT NULL UNIQUE,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);

-- Token usage ledger and daily quota (docs/05 §12.4).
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
  created_at REAL NOT NULL,
  tenant_id TEXT NOT NULL DEFAULT 'default');  -- docs/14 T4: per-tenant usage/quota
CREATE INDEX IF NOT EXISTS idx_usage_user_day ON usage_records(agent_user_id, day);
-- idx_usage_tenant_day is created after _migrate in connect(): pre-T4 DBs have
-- usage_records without tenant_id, so the index must not run inside SCHEMA.

-- Durable inbox: one serial consumer per agent_user; front/agent events land
-- here first, then are consumed (docs/13 §5).
CREATE TABLE IF NOT EXISTS inbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, event_id TEXT NOT NULL, type TEXT NOT NULL,
  agent_user_id TEXT, run_id TEXT, session_id TEXT, payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','processing','done','failed','ignored')),
  received_at REAL NOT NULL, processed_at REAL, error TEXT);
CREATE INDEX IF NOT EXISTS idx_inbox_event ON inbox(source, event_id);
CREATE INDEX IF NOT EXISTS idx_inbox_user ON inbox(agent_user_id, status, id);

-- Every user-facing message goes through the outbox first, delivered per user
-- in order (kind: send | update | action). `action` rows are ActionInvoked
-- forwards to the panel webhook (docs/13 §5.6).
CREATE TABLE IF NOT EXISTS outbox(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, msg_id TEXT NOT NULL UNIQUE, agent_user_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('send','update','action')), payload_json TEXT NOT NULL,
  run_id TEXT,  -- agent run that issued this card (docs/13 §7 dedupe); NULL for non-card sends
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL, last_error TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_outbox_user ON outbox(agent_user_id, status, seq);

-- Issued message refs for PUT /messages/{ref} through front (migrated from panel).
CREATE TABLE IF NOT EXISTS message_records(
  message_ref TEXT PRIMARY KEY, msg_id TEXT NOT NULL UNIQUE, agent_user_id TEXT NOT NULL, last_seq INTEGER NOT NULL,
  created_at REAL NOT NULL);

-- Rate-limit records for fixed rejection notices (quota exceeded / disabled).
CREATE TABLE IF NOT EXISTS notices(agent_user_id TEXT NOT NULL, kind TEXT NOT NULL, last_at REAL NOT NULL,
  PRIMARY KEY(agent_user_id, kind));

-- Reconcile cursors for agent event replay (docs/05 §5.5).
CREATE TABLE IF NOT EXISTS reconcile_cursors(
  session_id TEXT PRIMARY KEY, last_run_id TEXT, last_seq INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL);

-- Card dedupe (docs/13 §7): when a run issued a confirm card, its trailing
-- message.completed text is dropped. run_id -> the panel's card outbox msg_id.
CREATE TABLE IF NOT EXISTS run_cards(
  run_id TEXT PRIMARY KEY, card_msg_id TEXT NOT NULL, created_at REAL NOT NULL);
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
    # after _migrate: tenant_id is added to pre-T4 usage_records tables here
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_tenant_day ON usage_records(tenant_id, day)")
    return conn


async def _migrate(conn: aiosqlite.Connection) -> None:
    """Additive columns for DBs created before docs/14 T1 (tenant_id) / T4
    (usage_records attribution)."""
    for table in ("agent_users", "channel_bindings", "binding_states", "usage_records"):
        cols = {r[1] for r in await conn.execute_fetchall(f"PRAGMA table_info({table})")}
        if "tenant_id" not in cols:
            await conn.execute(
                f"ALTER TABLE {table} ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")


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