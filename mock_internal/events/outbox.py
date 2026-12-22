"""Transactional outbox + delivery worker (docs/01 §7)."""

import asyncio
import json
import logging
from datetime import datetime, timezone

import aiosqlite
import httpx

from common import clock, signing
from common.ids import new_id
from mock_internal import db
from mock_internal.config import SYSTEM_WEBHOOK_SECRETS

log = logging.getLogger("mock_internal.events")

BACKOFF = [1, 5, 30, 120, 600]
MAX_ATTEMPTS = 8


async def enqueue(conn: aiosqlite.Connection, type_: str, data: dict, system: str) -> str:
    """Must be called inside the business transaction."""
    assert conn.in_transaction, "enqueue() must run inside the business transaction"
    now = clock.now()
    event_id = new_id("evt")
    await db.run(
        conn,
        "INSERT INTO event_outbox(event_id,type,data_json,next_attempt_at,created_at,system) VALUES(?,?,?,?,?,?)",
        event_id, type_, json.dumps(data, ensure_ascii=False), now, now, system,
    )
    return event_id


def _envelope(row: aiosqlite.Row) -> bytes:
    iso = datetime.fromtimestamp(row["created_at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {"event_id": row["event_id"], "type": row["type"], "ts": iso, "data": json.loads(row["data_json"])}
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


async def deliver_one(conn: aiosqlite.Connection, row: aiosqlite.Row, settings, client: httpx.AsyncClient) -> str:
    body = _envelope(row)
    system = row["system"]
    url = f"{settings.webhook_base}/{system}"
    secret = SYSTEM_WEBHOOK_SECRETS[system]
    headers = {"Content-Type": "application/json", **signing.make_headers(secret, body)}
    status, error = None, None
    try:
        resp = await client.post(url, content=body, headers=headers)
        status = resp.status_code
    except httpx.HTTPError as e:
        error = f"{type(e).__name__}: {e}"

    now = clock.now()
    if status is not None and 200 <= status < 300:
        await db.run(conn, "UPDATE event_outbox SET status='sent', last_error=NULL WHERE event_id=?", row["event_id"])
        return "sent"
    permanent = status is not None and 400 <= status < 500 and status != 429
    if status is not None:
        error = f"HTTP {status}"
    attempts = row["attempts"] + 1
    if permanent or attempts >= MAX_ATTEMPTS:
        await db.run(
            conn,
            "UPDATE event_outbox SET status='dead', attempts=?, last_error=? WHERE event_id=?",
            attempts, error, row["event_id"],
        )
        return "dead"
    delay = BACKOFF[min(attempts - 1, len(BACKOFF) - 1)]
    await db.run(
        conn,
        "UPDATE event_outbox SET attempts=?, last_error=?, next_attempt_at=? WHERE event_id=?",
        attempts, error, now + delay, row["event_id"],
    )
    return "pending"


async def process_due(conn: aiosqlite.Connection, settings, client: httpx.AsyncClient, limit: int = 50) -> int:
    rows = await db.fetchall(
        conn,
        "SELECT * FROM event_outbox WHERE status='pending' AND next_attempt_at<=? ORDER BY created_at LIMIT ?",
        clock.now(), limit,
    )
    for row in rows:
        await deliver_one(conn, row, settings, client)
    return len(rows)


async def resend_dead(conn: aiosqlite.Connection, event_id: str) -> bool:
    async with db.tx(conn):
        n = await db.run(
            conn,
            "UPDATE event_outbox SET status='pending', attempts=0, next_attempt_at=? WHERE event_id=? AND status='dead'",
            clock.now(), event_id,
        )
    return n > 0


class Worker:
    def __init__(self, settings):
        self.settings = settings
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="outbox-worker")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        conn = await db.connect(self.settings.db_path)
        async with httpx.AsyncClient(timeout=5.0) as client:
            while not self._stop.is_set():
                try:
                    await process_due(conn, self.settings, client)
                except Exception:
                    log.exception("outbox worker error")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
        await conn.close()