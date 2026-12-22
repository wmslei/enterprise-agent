"""Wire-level helpers for the contract suite: signed event posts, read-only
DB inspection, and a direct OAuth token grab against mock_internal."""
import json
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx

from common import signing
from mock_internal.seed import PASSWORD


def post_event(hub_url: str, endpoint: str, key: str, event_type: str, data: dict,
               event_id: str | None = None, ts: str | None = None) -> httpx.Response:
    """POST a signed event envelope to the control plane /webhooks/{endpoint}."""
    body = json.dumps({
        "event_id": event_id or f"evt_{uuid.uuid4().hex}",
        "type": event_type,
        "ts": ts or datetime.now(timezone.utc).isoformat(),
        "data": data,
    }, ensure_ascii=False).encode()
    ts_header = str(int(time.time()))
    headers = {"Content-Type": "application/json",
               "X-Timestamp": ts_header,
               "X-Signature": signing.sign(key, ts_header, body)}
    return httpx.post(f"{hub_url}/webhooks/{endpoint}", content=body, headers=headers, timeout=10)


def post_event_stale_ts(hub_url: str, endpoint: str, key: str, event_type: str,
                        data: dict, age_seconds: int = 400) -> httpx.Response:
    """POST a correctly-signed event whose timestamp is too old (-> 401)."""
    ts_header = str(int(time.time()) - age_seconds)
    body = json.dumps({
        "event_id": f"evt_{uuid.uuid4().hex}", "type": event_type,
        "ts": datetime.now(timezone.utc).isoformat(), "data": data,
    }, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json",
               "X-Timestamp": ts_header,
               "X-Signature": signing.sign(key, ts_header, body)}
    return httpx.post(f"{hub_url}/webhooks/{endpoint}", content=body, headers=headers, timeout=10)


def read_rows(db_path: str, sql: str, args=()) -> list[dict]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def internal_token(services, uid: str, password: str = PASSWORD, system: str = "oa") -> str:
    """Drive the OAuth authorization-code flow directly against mock_internal
    and return an access token for `uid` (full default scopes for `system`)."""
    cfg = services.hub.systems[system]
    c = httpx.Client(base_url=services.internal_url, follow_redirects=False, timeout=15)
    try:
        r = c.get(f"/{system}/oauth/authorize", params={
            "client_id": cfg.client_id,
            "redirect_uri": services.internal.oauth_redirect_uri,
            "state": f"st_{uuid.uuid4().hex}",
            "response_type": "code",
        })
        assert r.status_code == 303 and r.headers["location"].startswith(f"/{system}/login"), r.text
        nxt = parse_qs(urlparse(r.headers["location"]).query)["next"][0]
        r = c.post(f"/{system}/login", data={"username": uid, "password": password, "next": nxt})
        assert r.status_code == 303, r.text
        r = c.get(r.headers["location"])  # authorize with session -> consent page
        assert r.status_code == 200, r.text
        fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', r.text))
        assert fields.get("csrf"), "consent page has no csrf field"
        r = c.post(str(r.url), data={**fields, "decision": "allow"})
        assert r.status_code == 302, r.text
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        r = c.post(f"/{system}/oauth/token", data={
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": services.internal.oauth_redirect_uri,
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
        })
        assert r.status_code == 200, r.text
        return r.json()["access_token"]
    finally:
        c.close()


def api(internal_url: str, token: str, method: str, path: str, **kw) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}", **kw.pop("headers", {})}
    return httpx.request(method, f"{internal_url}{path}",
                         headers=headers, timeout=10, **kw)