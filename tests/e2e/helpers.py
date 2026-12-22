"""Shared helpers for the live four-service e2e/contract tests.

Everything here is synchronous on purpose: the services run as real uvicorn
servers in background threads, so tests talk to them over real HTTP/WS.
"""
import json
import re
import sqlite3
import time

import httpx
from websockets.sync.client import connect as ws_connect

PASSWORD = "ChangeMe123!"  # mock_internal.seed.PASSWORD, demo only
CHAT_PASSWORD = "secret123"


# --- chat channel (gateway module) ------------------------------------------

def register_chat(gateway_url: str, username: str, password: str = CHAT_PASSWORD) -> None:
    r = httpx.post(f"{gateway_url}/chat/register",
                   json={"username": username, "password": password}, timeout=10)
    assert r.status_code == 201, r.text


def login_chat(gateway_url: str, username: str, password: str = CHAT_PASSWORD) -> str:
    r = httpx.post(f"{gateway_url}/chat/login",
                   json={"username": username, "password": password}, timeout=10)
    assert r.status_code == 200, r.text
    return r.json()["token"]


class ChatWS:
    """A synchronous WS client session against the simple_chat adapter."""

    def __init__(self, gateway_url: str, token: str):
        self.ws = ws_connect(gateway_url.replace("http://", "ws://") + "/chat/ws", legacy=True)
        self.ws.send(json.dumps({"kind": "hello", "token": token}))
        self.ready = self.recv_kind("ready", timeout=10)

    def send(self, text: str) -> None:
        self.ws.send(json.dumps({"kind": "message", "text": text}))

    def send_frame(self, frame: dict) -> None:
        self.ws.send(json.dumps(frame))

    def recv_kind(self, kind: str, timeout: float = 30.0, pred=None) -> dict:
        """Receive frames until one matches `kind` (and optional pred)."""
        deadline = time.monotonic() + timeout
        seen = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"timeout waiting for frame kind={kind!r}; frames seen: {seen}")
            try:
                raw = self.ws.recv(timeout=remaining)
            except TimeoutError:
                continue
            except Exception as e:  # gateway closed etc.
                raise AssertionError(f"WS error while waiting for {kind!r}: {e}") from e
            frame = json.loads(raw)
            seen.append({k: frame.get(k) for k in ("kind", "code", "text") if k in frame})
            if frame.get("kind") == kind and (pred is None or pred(frame)):
                return frame

    def recv_message(self, timeout: float = 30.0, pred=None) -> dict:
        return self.recv_kind("message", timeout=timeout, pred=pred)

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def extract_bind_link(text: str) -> str:
    m = re.search(r"https?://\S+", text)
    assert m, f"no bind link in guide message: {text!r}"
    return m.group(0)


def browser_oauth_bind(link: str, username: str, password: str = PASSWORD) -> str:
    """Simulate a browser through the OAuth bind flow; returns the final page text."""
    c = httpx.Client(follow_redirects=True, timeout=15)
    try:
        # control plane /oauth/bind?state=... -> internal /oauth/authorize -> /login?next=...
        r = c.get(link)
        assert r.status_code == 200, f"login page failed: {r.status_code}"
        assert "/login" in str(r.url), f"unexpected redirect target: {r.url}"
        next_url = r.url.params.get("next", "/admin")

        # log in as the internal user; redirect lands on the consent page
        r = c.post(str(r.url), data={"username": username, "password": password, "next": next_url})
        assert r.status_code == 200, f"consent page failed: {r.status_code}"
        fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', r.text))
        assert fields.get("csrf"), "consent page has no csrf field"

        # allow; redirect lands on core /oauth/callback which finishes the bind
        r = c.post(str(r.url), data={**fields, "decision": "allow"})
        assert r.status_code == 200, f"callback page failed: {r.status_code}"
        return r.text
    finally:
        c.close()


def bind_user(services, chat_user: str, internal_user: str,
              timeout: float = 30.0) -> tuple[ChatWS, str]:
    """Register a chat account, connect, and complete the OAuth bind. Returns (ws, token)."""
    register_chat(services.gateway_url, chat_user)
    token = login_chat(services.gateway_url, chat_user)
    ws = ChatWS(services.gateway_url, token)
    assert ws.ready["bound"] is False
    ws.send("你好")
    guide = ws.recv_message(timeout=timeout, pred=lambda f: "绑定" in f.get("text", ""))
    page = browser_oauth_bind(extract_bind_link(guide["text"]), internal_user)
    assert "绑定成功" in page, f"bind page missing success marker: {page[:200]}"
    bound = ws.recv_message(timeout=timeout, pred=lambda f: f.get("text", "").startswith("已绑定到"))
    assert bound, "no bound confirmation"
    return ws, token


# --- internal system -------------------------------------------------------------

def admin_login(internal_url: str) -> httpx.Client:
    c = httpx.Client(timeout=15)
    r = c.post(f"{internal_url}/oa/login",
               data={"username": "admin", "password": PASSWORD, "next": "/admin"})
    assert r.status_code == 303, f"admin login failed: {r.status_code}"
    return c


def admin_create_approval(admin: httpx.Client, internal_url: str, as_uid: str, type_: str,
                          title: str, reason: str = "", amount: float | None = None) -> dict:
    # admin writes require the session csrf token rendered on admin pages
    page = admin.get(f"{internal_url}/admin/approvals")
    assert page.status_code == 200, f"admin page failed: {page.status_code}"
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert csrf, "admin page has no csrf field"
    data = {"csrf": csrf.group(1), "as_uid": as_uid, "type": type_, "title": title, "reason": reason}
    if amount is not None:
        data["amount"] = str(amount)
    r = admin.post(f"{internal_url}/admin/approvals", data=data)
    assert r.status_code in (200, 302, 303), f"approval submit failed: {r.status_code} {r.text[:200]}"
    return {"as_uid": as_uid, "type": type_, "title": title}


def approval_row(internal_db: str, approval_id: str) -> tuple | None:
    """Read (status, version, approver_uid) from the internal DB (WAL, read-only)."""
    for _ in range(20):
        try:
            con = sqlite3.connect(f"file:{internal_db}?mode=ro", uri=True, timeout=2)
            try:
                return con.execute(
                    "SELECT status, version, approver_uid FROM approvals WHERE id=?",
                    (approval_id,)).fetchone()
            finally:
                con.close()
        except sqlite3.OperationalError:
            time.sleep(0.2)
    raise AssertionError("internal DB locked")


def find_approval_by_title(internal_db: str, title: str) -> str:
    con = sqlite3.connect(f"file:{internal_db}?mode=ro", uri=True, timeout=2)
    try:
        row = con.execute("SELECT id FROM approvals WHERE title=? ORDER BY seq DESC LIMIT 1",
                          (title,)).fetchone()
    finally:
        con.close()
    assert row, f"approval not found: {title}"
    return row[0]


# --- misc --------------------------------------------------------------------------

def wait_until(fn, timeout: float = 30.0, interval: float = 0.25):
    """Poll fn() until truthy; returns the last value (for assertion messages)."""
    deadline = time.monotonic() + timeout
    value = fn()
    while not value and time.monotonic() < deadline:
        time.sleep(interval)
        value = fn()
    return value