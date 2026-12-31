import time
from datetime import datetime, timezone


def now() -> float:
    """Unix seconds. Always call as `clock.now()` so tests can monkeypatch it."""
    return time.time()


def now_iso() -> str:
    """UTC ISO-8601 timestamp for webhook envelope `ts` fields."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
