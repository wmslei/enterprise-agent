import time


def now() -> float:
    """Unix seconds. Always call as `clock.now()` so tests can monkeypatch it."""
    return time.time()
