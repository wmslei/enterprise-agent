"""Transactional outbox + delivery worker (docs/01 §7)."""

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone

import httpx

from common import clock, signing
from common.ids import new_id
from mock_internal import db

log = logging.getLogger("mock_internal.events")

BACKOFF = [1, 5, 30, 120, 600]
MAX_ATTEMPTS = 8


def enqueue(conn: sqlite3.Connection, type_: str, data: dict) -> str:
    """Must be called inside the business transaction."""
    assert conn.in_transaction, "enqueue() must run inside the business transaction"
    now = clock.now()
    event_id = new_id("evt")
    conn.execute(
        "INSERT INTO event_outbox(event_id,type,data_json,next_attempt_at,created_at) VALUES(?,?,?,?,?)",
        (event_id, type_, json.dumps(data, ensure_ascii=False), now, now),
    )
    return event_id


def _envelope(row: sqlite3.Row) -> bytes:
    iso = datetime.fromtimestamp(row["created_at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {"event_id": row["event_id"], "type": row["type"], "ts": iso, "data": json.loads(row["data_json"])}
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


def deliver_one(conn: sqlite3.Connection, row: sqlite3.Row, settings, client: httpx.Client) -> str:
    body = _envelope(row)
    headers = {"Content-Type": "application/json", **signing.make_headers(settings.k_internal_to_core, body)}
    status, error = None, None
    try:
        resp = client.post(f"{settings.core_webhook_url}/webhooks/internal", content=body, headers=headers)
        status = resp.status_code
    except httpx.HTTPError as e:
        error = f"{type(e).__name__}: {e}"

    now = clock.now()
    if status is not None and 200 <= status < 300:
        conn.execute("UPDATE event_outbox SET status='sent', last_error=NULL WHERE event_id=?", (row["event_id"],))
        return "sent"
    permanent = status is not None and 400 <= status < 500 and status != 429
    if status is not None:
        error = f"HTTP {status}"
    attempts = row["attempts"] + 1
    if permanent or attempts >= MAX_ATTEMPTS:
        conn.execute(
            "UPDATE event_outbox SET status='dead', attempts=?, last_error=? WHERE event_id=?",
            (attempts, error, row["event_id"]),
        )
        return "dead"
    delay = BACKOFF[min(attempts - 1, len(BACKOFF) - 1)]
    conn.execute(
        "UPDATE event_outbox SET attempts=?, last_error=?, next_attempt_at=? WHERE event_id=?",
        (attempts, error, now + delay, row["event_id"]),
    )
    return "pending"


def process_due(conn: sqlite3.Connection, settings, client: httpx.Client, limit: int = 50) -> int:
    rows = conn.execute(
        "SELECT * FROM event_outbox WHERE status='pending' AND next_attempt_at<=? ORDER BY created_at LIMIT ?",
        (clock.now(), limit),
    ).fetchall()
    for row in rows:
        deliver_one(conn, row, settings, client)
    return len(rows)


def resend_dead(conn: sqlite3.Connection, event_id: str) -> bool:
    with db.tx(conn):
        cur = conn.execute(
            "UPDATE event_outbox SET status='pending', attempts=0, next_attempt_at=? WHERE event_id=? AND status='dead'",
            (clock.now(), event_id),
        )
    return cur.rowcount > 0


class Worker:
    def __init__(self, settings):
        self.settings = settings
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="outbox-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        conn = db.connect(self.settings.db_path)
        with httpx.Client(timeout=5.0) as client:
            while not self._stop.wait(1.0):
                try:
                    process_due(conn, self.settings, client)
                except Exception:
                    log.exception("outbox worker error")
        conn.close()
