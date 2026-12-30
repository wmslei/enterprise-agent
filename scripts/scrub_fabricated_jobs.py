"""One-time repair: scrub fabricated job ids from persisted session history.

The fabrication probe (scripts/fabrication_probe.py) showed the model imitates
job ids found in its own history. Ids that were never real (not in the jobs
table) are lies cemented into context — they compound. This script replaces
every such token in session_messages.content_json and sessions.summary with a
clearly-invalid placeholder, so replayed history no longer offers a template
to imitate.

Scope is deliberately limited to context sources (messages + summaries);
run_events/jobs rows are an audit trail and stay untouched.

Usage:
  PYTHONPATH=. uv run python scripts/scrub_fabricated_jobs.py          # dry run
  PYTHONPATH=. uv run python scripts/scrub_fabricated_jobs.py --apply  # write
"""

import argparse
import re
import sqlite3
import sys
import time

from agent_core.config import Settings

TOKEN = re.compile(r"job_[0-9a-f]{8,}")
PLACEHOLDER = "〔已失效任务号〕"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None, help="defaults to Settings.db_path")
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    args = ap.parse_args()

    db_path = args.db or Settings.from_env().db_path
    conn = sqlite3.connect(db_path)
    try:
        real = {r[0] for r in conn.execute("SELECT job_id FROM jobs")}

        def is_fabricated(tok: str) -> bool:
            # A short token that prefixes a real id is a legitimate shorthand.
            return tok not in real and not any(r.startswith(tok) for r in real)

        stats: dict[str, int] = {}
        rows_msg = rows_sum = 0

        if args.apply:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = f"{db_path}.bak-{stamp}"
            dst = sqlite3.connect(backup)
            with dst:
                conn.backup(dst)
            dst.close()
            print(f"backup → {backup}")

        for table, col in (("session_messages", "content_json"), ("sessions", "summary")):
            for rowid, content in conn.execute(f"SELECT rowid, {col} FROM {table}"):
                if not isinstance(content, str) or "job_" not in content:
                    continue
                hits = [t for t in TOKEN.findall(content) if is_fabricated(t)]
                if not hits:
                    continue
                new = content
                for t in set(hits):
                    stats[t] = stats.get(t, 0) + 1
                    new = new.replace(t, PLACEHOLDER)
                if args.apply:
                    conn.execute(f"UPDATE {table} SET {col}=? WHERE rowid=?", (new, rowid))
                if table == "session_messages":
                    rows_msg += 1
                else:
                    rows_sum += 1

        total = sum(stats.values())
        print(f"fabricated tokens found: {len(stats)} distinct, {total} occurrences")
        for t, n in sorted(stats.items(), key=lambda kv: -kv[1]):
            print(f"  {t} ×{n}")
        print(f"affected rows: session_messages={rows_msg}, sessions.summary={rows_sum}")
        if args.apply:
            conn.commit()
            print("APPLIED")
        else:
            print("dry run — re-run with --apply to write")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())