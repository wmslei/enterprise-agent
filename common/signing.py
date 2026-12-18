"""Service-to-service HMAC signing (docs/00-contracts.md §2.2)."""

import hashlib
import hmac

from common import clock

TOLERANCE_SECONDS = 300


def sign(secret: str, timestamp: str, body: bytes) -> str:
    msg = timestamp.encode() + b"." + body
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def make_headers(secret: str, body: bytes) -> dict[str, str]:
    ts = str(int(clock.now()))
    return {"X-Timestamp": ts, "X-Signature": sign(secret, ts, body)}


def verify(secret: str, timestamp: str | None, signature: str | None, body: bytes) -> bool:
    if not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(clock.now() - ts) > TOLERANCE_SECONDS:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature)
