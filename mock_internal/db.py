import os
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS departments(id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(
  uid TEXT PRIMARY KEY, name TEXT NOT NULL, department_id TEXT NOT NULL REFERENCES departments(id),
  manager_uid TEXT, roles_json TEXT NOT NULL DEFAULT '["employee"]',
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled')),
  password_hash TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_clients(
  client_id TEXT PRIMARY KEY, client_secret_hash TEXT NOT NULL, redirect_uris_json TEXT NOT NULL, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auth_codes(
  code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, uid TEXT NOT NULL, redirect_uri TEXT NOT NULL,
  scope TEXT NOT NULL, expires_at REAL NOT NULL, used_at REAL);
CREATE TABLE IF NOT EXISTS tokens(
  token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('access','refresh')),
  uid TEXT NOT NULL, client_id TEXT NOT NULL, scope TEXT NOT NULL, expires_at REAL NOT NULL,
  revoked_at REAL, chain_id TEXT NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_tokens_uid ON tokens(uid);
CREATE INDEX IF NOT EXISTS idx_tokens_chain ON tokens(chain_id);
CREATE TABLE IF NOT EXISTS sessions(
  sid_hash TEXT PRIMARY KEY, uid TEXT NOT NULL, csrf TEXT NOT NULL, expires_at REAL NOT NULL);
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
  event_id TEXT PRIMARY KEY, type TEXT NOT NULL, data_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL, last_error TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_outbox_due ON event_outbox(status, next_attempt_at);
"""


def connect(path: str) -> sqlite3.Connection:
    # autocommit mode; transactions are explicit via tx()
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(path: str) -> None:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
