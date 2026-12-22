import asyncio
import os
from contextlib import asynccontextmanager

import aiosqlite

# Same access pattern as agent_core.db: one event loop, per-connection tx lock,
# nested tx() within the same task joins the outer transaction.

SCHEMA = """
-- Mapping A: channel identity (channel, channel_user_id) <-> agent_user_id
CREATE TABLE IF NOT EXISTS channel_bindings(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel TEXT NOT NULL, channel_user_id TEXT NOT NULL, agent_user_id TEXT NOT NULL,
  display_name TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL,
  system TEXT,  -- internal system authorized at bind time (docs/10 §6.2, record-only)
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','unbound')),
  created_at REAL NOT NULL, unbound_at REAL);
CREATE UNIQUE INDEX IF NOT EXISTS uq_bindings_active
  ON channel_bindings(channel, channel_user_id) WHERE status='active';
-- one agent_user may hold only one active binding per channel (docs/10 §5.1)
CREATE UNIQUE INDEX IF NOT EXISTS uq_bindings_agent_active
  ON channel_bindings(channel, agent_user_id) WHERE status='active';
CREATE INDEX IF NOT EXISTS idx_bindings_user ON channel_bindings(agent_user_id, status, priority);

-- Binding states store only the SHA-256 hash; plaintext lives only in the link sent to the user.
CREATE TABLE IF NOT EXISTS binding_states(
  state_hash TEXT PRIMARY KEY, channel TEXT NOT NULL, channel_user_id TEXT NOT NULL,
  created_at REAL NOT NULL, expires_at REAL NOT NULL, used_at REAL);
CREATE INDEX IF NOT EXISTS idx_bind_states_identity ON binding_states(channel, channel_user_id, used_at);

CREATE TABLE IF NOT EXISTS bind_throttle(
  channel TEXT NOT NULL, channel_user_id TEXT NOT NULL, window_start REAL NOT NULL,
  link_count INTEGER NOT NULL DEFAULT 0, notice_sent INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(channel, channel_user_id));

-- Conversation routing table: conversation_id is handed to the control plane and returned on replies.
CREATE TABLE IF NOT EXISTS conversations(
  conversation_id TEXT PRIMARY KEY, channel TEXT NOT NULL, channel_user_id TEXT NOT NULL,
  agent_user_id TEXT NOT NULL, conversation_ref TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'direct',
  metadata_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, last_active_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS uq_conversations_ref
  ON conversations(channel, channel_user_id, conversation_ref);

CREATE TABLE IF NOT EXISTS inbound_dedupe(
  channel TEXT NOT NULL, channel_message_id TEXT NOT NULL, message_id TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(channel, channel_message_id));

-- Issued message refs (for PUT /messages/{ref}) and their delivery targets.
CREATE TABLE IF NOT EXISTS message_refs(
  message_ref TEXT PRIMARY KEY, agent_user_id TEXT NOT NULL, last_seq INTEGER NOT NULL, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS message_deliveries(
  message_ref TEXT NOT NULL, channel TEXT NOT NULL, channel_user_id TEXT NOT NULL,
  channel_message_id TEXT, PRIMARY KEY(message_ref, channel));

CREATE TABLE IF NOT EXISTS outbound_log(
  msg_id TEXT PRIMARY KEY, response_json TEXT NOT NULL, created_at REAL NOT NULL);

-- Events queued for the control-plane webhook; per agent_user strict FIFO (head-of-line blocking).
CREATE TABLE IF NOT EXISTS hub_outbox(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, agent_user_id TEXT NOT NULL,
  type TEXT NOT NULL, data_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL, last_error TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_hub_outbox_user ON hub_outbox(agent_user_id, status, seq);

-- simple_chat adapter tables (docs/02 §9.2). `delivered` tracks whether an outbound
-- message was ever pushed to a live connection, so reconnecting without last_seen_id
-- only replays messages that were never delivered.
CREATE TABLE IF NOT EXISTS chat_accounts(
  channel_user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '',
  password_hash TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS chat_sessions(
  token_hash TEXT PRIMARY KEY, channel_user_id TEXT NOT NULL, expires_at REAL NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_user ON chat_sessions(channel_user_id);
CREATE TABLE IF NOT EXISTS chat_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel_user_id TEXT NOT NULL,
  direction TEXT NOT NULL CHECK(direction IN ('in','out')),
  payload_json TEXT NOT NULL, message_ref TEXT, delivered INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL, updated_at REAL NOT NULL, version INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS idx_chat_messages_user ON chat_messages(channel_user_id, id);
"""


async def connect(path: str) -> aiosqlite.Connection:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = await aiosqlite.connect(path, isolation_level=None)  # autocommit; tx() manages transactions
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.executescript(SCHEMA)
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