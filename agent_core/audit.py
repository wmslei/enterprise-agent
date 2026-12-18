"""Append-only, hash-chained audit log (docs/03 §12).

Never pass tokens, codes, passwords, message bodies or tool output as detail:
those keys are dropped defensively.
"""

import hashlib
import json
import sqlite3
import sys

from common import clock

GENESIS = "0" * 64
_FORBIDDEN = {"token", "access_token", "refresh_token", "password", "code", "content", "text", "secret"}


def _canonical(ts, agent_user_id, actor, action, target, detail) -> str:
    return json.dumps([ts, agent_user_id, actor, action, target, detail], sort_keys=True, ensure_ascii=False)


class Audit:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def write(self, agent_user_id: str | None, actor: str, action: str, target: str | None = None,
              detail: dict | None = None) -> None:
        detail = {k: v for k, v in (detail or {}).items() if k not in _FORBIDDEN}
        last = self.conn.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        prev = last["hash"] if last else GENESIS
        ts = clock.now()
        h = hashlib.sha256((prev + _canonical(ts, agent_user_id, actor, action, target, detail)).encode()).hexdigest()
        self.conn.execute(
            "INSERT INTO audit_log(ts,agent_user_id,actor,action,target,detail_json,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?)",
            (ts, agent_user_id, actor, action, target, json.dumps(detail, sort_keys=True, ensure_ascii=False), prev, h),
        )

    def verify(self) -> tuple[bool, int | None]:
        """Returns (ok, first_bad_id)."""
        prev = GENESIS
        for r in self.conn.execute("SELECT * FROM audit_log ORDER BY id"):
            expect = hashlib.sha256(
                (prev + _canonical(r["ts"], r["agent_user_id"], r["actor"], r["action"], r["target"],
                                   json.loads(r["detail_json"]))).encode()
            ).hexdigest()
            if r["prev_hash"] != prev or r["hash"] != expect:
                return False, r["id"]
            prev = r["hash"]
        return True, None


if __name__ == "__main__":
    from agent_core import db
    from agent_core.config import Settings

    ok, bad = Audit(db.connect(Settings.from_env().db_path)).verify()
    print("audit chain OK" if ok else f"audit chain BROKEN at id={bad}")
    sys.exit(0 if ok else 1)
