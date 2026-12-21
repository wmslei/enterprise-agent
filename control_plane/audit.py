"""Append-only, hash-chained audit log (docs/03 §12).

Never pass tokens, codes, passwords, message bodies or tool output as detail:
those keys are dropped defensively.
"""

import asyncio
import hashlib
import json
import sys

import aiosqlite

from control_plane import db
from common import clock

GENESIS = "0" * 64
_FORBIDDEN = {"token", "access_token", "refresh_token", "password", "code", "content", "text", "secret"}


def _canonical(ts, agent_user_id, actor, action, target, detail) -> str:
    return json.dumps([ts, agent_user_id, actor, action, target, detail], sort_keys=True, ensure_ascii=False)


class Audit:
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn

    async def write(self, agent_user_id: str | None, actor: str, action: str, target: str | None = None,
                    detail: dict | None = None) -> None:
        detail = {k: v for k, v in (detail or {}).items() if k not in _FORBIDDEN}
        async with db.tx(self.conn):
            last = await db.fetchone(self.conn, "SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1")
            prev = last["hash"] if last else GENESIS
            ts = clock.now()
            h = hashlib.sha256((prev + _canonical(ts, agent_user_id, actor, action, target, detail)).encode()).hexdigest()
            await db.run(
                self.conn,
                "INSERT INTO audit_log(ts,agent_user_id,actor,action,target,detail_json,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?)",
                ts, agent_user_id, actor, action, target, json.dumps(detail, sort_keys=True, ensure_ascii=False), prev, h,
            )

    async def verify(self) -> tuple[bool, int | None]:
        """Returns (ok, first_bad_id)."""
        prev = GENESIS
        for r in await db.fetchall(self.conn, "SELECT * FROM audit_log ORDER BY id"):
            expect = hashlib.sha256(
                (prev + _canonical(r["ts"], r["agent_user_id"], r["actor"], r["action"], r["target"],
                                   json.loads(r["detail_json"]))).encode()
            ).hexdigest()
            if r["prev_hash"] != prev or r["hash"] != expect:
                return False, r["id"]
            prev = r["hash"]
        return True, None


if __name__ == "__main__":
    from control_plane.config import Settings

    async def _verify():
        conn = await db.connect(Settings.from_env().db_path)
        try:
            return await Audit(conn).verify()
        finally:
            await conn.close()

    ok, bad = asyncio.run(_verify())
    print("audit chain OK" if ok else f"audit chain BROKEN at id={bad}")
    sys.exit(0 if ok else 1)
