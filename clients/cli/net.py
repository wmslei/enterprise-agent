"""IO for the CLI client: token store, HTTP auth/history, WebSocket session.

Wire protocol matches the simple_chat adapter (docs/02 §9); frames are keyed
by `kind`, same as clients/web. The token never appears in URLs or logs (C-23).
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
import time
import uuid
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import httpx
import websockets

from .core import Action, CardBoard, PendingCard, render_card, sanitize

DEFAULT_SERVER = "http://localhost:8002"
TOKEN_PATH = Path.home() / ".enterprise-agent" / "cli.json"
MAX_TEXT_BYTES = 16 * 1024


# --- token store (0600, C-23) -------------------------------------------------

def load_token(path: Path = TOKEN_PATH) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_token(data: dict, path: Path = TOKEN_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # 0600


def clear_token(path: Path = TOKEN_PATH) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


# --- HTTP API -----------------------------------------------------------------

def ws_url(server: str) -> str:
    parts = urlsplit(server)
    scheme = "wss" if parts.scheme == "https" else "ws"
    return f"{scheme}://{parts.netloc}/chat/ws"


class Api:
    def __init__(self, server: str):
        self.server = server.rstrip("/")

    def register(self, username: str, password: str) -> None:
        r = httpx.post(f"{self.server}/chat/register",
                       json={"username": username, "password": password}, timeout=10)
        r.raise_for_status()

    def login(self, username: str, password: str) -> dict:
        r = httpx.post(f"{self.server}/chat/login",
                       json={"username": username, "password": password}, timeout=10)
        r.raise_for_status()
        return r.json()  # {"token": ..., "expires_in": ...}

    def logout(self, token: str) -> None:
        httpx.post(f"{self.server}/chat/logout",
                   headers={"Authorization": f"Bearer {token}"}, timeout=10)

    def history(self, token: str, before_id: int | None = None, limit: int = 20) -> list[dict]:
        params: dict = {"limit": limit}
        if before_id is not None:
            params["before_id"] = before_id
        r = httpx.get(f"{self.server}/chat/history", params=params,
                      headers={"Authorization": f"Bearer {token}"}, timeout=10)
        r.raise_for_status()
        return r.json()["messages"]


# --- interactive session --------------------------------------------------------

Out = Callable[[str], None]


class Session:
    """Runs one chat session: WS receive loop + local stdin command loop.

    `emit` prints to the terminal; incoming server messages are printed on
    their own line with the prompt re-drawn so typing isn't corrupted (C-26).
    """

    def __init__(self, api: Api, token: str, board: CardBoard, out: Out,
                 input_fn: Callable[[], str], confirm_fn: Callable[[str], bool] | None = None):
        self.api = api
        self.token = token
        self.board = board
        self.out = out
        self.input_fn = input_fn  # blocking readline; runs in executor
        self.confirm_fn = confirm_fn  # blocking y/N question; defaults to input()
        self.ws: websockets.ClientConnection | None = None
        self.open = False
        self.last_seen_id: int | None = None
        self.pending_sends: set[str] = set()  # client_msg_ids awaiting ack
        self.backoff = 1.0
        self._stop = asyncio.Event()

    # -- output helpers -------------------------------------------------------

    def emit(self, text: str) -> None:
        self.out(sanitize(text))

    def _print_async(self, text: str) -> None:
        """Server-initiated output: own line + prompt redraw."""
        self.out("\n" + sanitize(text) + "\n> ")

    # -- frame handling ---------------------------------------------------------

    def _on_frame(self, frame: dict) -> None:
        kind = frame.get("kind")
        if kind == "ready":
            self.emit("已连接。" if frame.get("bound") else
                      "已连接（未绑定内部账号：发一条消息获取绑定链接）。")
        elif kind == "ack":
            self.pending_sends.discard(frame.get("client_msg_id"))
        elif kind == "message":
            self.last_seen_id = max(self.last_seen_id or 0, frame["id"])
            who = "对方" if frame.get("direction") == "out" else "我"
            self._print_async(f"[{who}] {frame.get('text', '')}")
        elif kind == "message_deleted":
            self.last_seen_id = max(self.last_seen_id or 0, frame["id"])  # recalled: nothing to print
        elif kind == "card":
            self.last_seen_id = max(self.last_seen_id or 0, frame["id"])
            self.board.add(PendingCard(
                message_ref=frame["message_ref"], action_token=frame["action_token"],
                title=frame.get("title", ""), summary=frame.get("summary", ""),
                details=[(d.get("label", ""), d.get("value", "")) for d in frame.get("details", [])],
                actions=[Action(a["id"], a.get("label", a["id"]), a.get("style", ""))
                         for a in frame.get("actions", [])],
                expires_at=frame.get("expires_at"),
            ))
            self._print_async(render_card(self.board.cards[-1]))
        elif kind == "card_update":
            card = self.board.resolve(frame["message_ref"], frame.get("status", ""), frame.get("text", ""))
            label = {"success": "已完成", "failed": "处理失败", "expired": "已过期",
                     "cancelled": "已取消"}.get(frame.get("status", ""), frame.get("status", ""))
            self._print_async(f"[卡片 {label}] {frame.get('text', '')}" +
                              ("" if card else "（卡片不在本地列表）"))
        elif kind == "error":
            code = frame.get("code", "")
            hints = {"rate_limited": "发送太频繁，请稍后再试", "too_long": "消息超过 16 KB",
                     "unknown_message_ref": "卡片已失效"}
            self._print_async(f"[错误] {hints.get(code, code)}")
        elif kind == "pong":
            pass

    # -- sending -----------------------------------------------------------------

    def send_message(self, text: str) -> bool:
        if not self.open or self.ws is None:
            self.emit("[未连接] 消息未发送，连接恢复后可重试")
            return False
        if len(text.encode()) > MAX_TEXT_BYTES:
            self.emit("[拦截] 消息超过 16 KB，未发送")
            return False
        client_msg_id = str(uuid.uuid4())
        self.pending_sends.add(client_msg_id)
        asyncio.get_running_loop().create_task(
            self.ws.send(json.dumps({"kind": "message", "client_msg_id": client_msg_id, "text": text})))
        return True

    def send_action(self, card: PendingCard, action: Action) -> None:
        if not self.open or self.ws is None:
            self.emit("[未连接] 操作未发送")
            return
        card.click_pending = True
        frame = {"kind": "action", "message_ref": card.message_ref,
                 "action_token": card.action_token, "action_id": action.id}
        asyncio.get_running_loop().create_task(self.ws.send(json.dumps(frame)))

    # -- local commands ------------------------------------------------------------

    def handle_line(self, line: str) -> bool:
        """Returns False to quit. Pure of network except send_message/send_action."""
        from .core import Command, confirm_echo, parse_command

        cmd = parse_command(line)
        if cmd.kind == "quit":
            return False
        if cmd.kind == "empty":
            return True
        if cmd.kind == "send":
            self.send_message(cmd.arg)
            return True
        if cmd.kind == "history":
            frames = self.api.history(self.token, limit=cmd.arg)
            if not frames:
                self.emit("（没有更早的消息）")
            for f in reversed(frames):
                if f.get("kind") == "message":
                    who = "对方" if f.get("direction") == "out" else "我"
                    self.emit(f"[{who}] {f.get('text', '')}")
                elif f.get("kind") == "card":
                    self.emit(f"[卡片] {f.get('title', '')}（见会话中的卡片）")
            return True
        if cmd.kind == "choice":
            return self._choose(cmd.arg)
        if cmd.kind == "help":
            self.emit(
                "本地命令：\n"
                "  <消息>        直接输入文字回车发送\n"
                "  :history [n]  拉取最近 n 条历史（默认 20）\n"
                "  :y / :n / :a N  确认 / 取消 / 选择第 N 个卡片按钮\n"
                "  :logout       退出登录（服务端会话失效并删除本地 token）\n"
                "  :quit         退出程序（保持登录）\n"
                "  :help         显示本帮助")
            return True
        if cmd.kind == "logout":
            try:
                self.api.logout(self.token)  # 服务端会话立即失效
            except Exception:
                pass  # 尽力而为：服务端失败也删本地
            clear_token()
            self.emit("已退出登录（服务端会话已失效，本地 token 已删除）。")
            return False
        self.emit(cmd.arg)  # unknown command hint
        return True

    def _choose(self, index: int) -> bool:
        from .core import confirm_echo

        pending = self.board.unresolved
        if not pending:
            self.emit("当前没有未处理的确认卡片")
            return True
        card = pending[-1]
        if not (0 <= index < len(card.actions)):
            self.emit(f"该卡片只有 {len(card.actions)} 个按钮")
            return True
        action = card.actions[index]
        self.emit(confirm_echo(self.board, card, action))
        if action.style == "danger":
            ask = self.confirm_fn or (lambda q: input(q).strip().lower() == "y")
            if not ask(f"确认{action.label}? [y/N] "):
                self.emit("已取消")
                return True
        self.send_action(card, action)
        return True

    # -- connection loop -------------------------------------------------------------

    async def _connect_once(self) -> None:
        url = ws_url(self.api.server)
        close_code = None
        try:
            async with websockets.connect(url, max_size=1 << 20) as ws:
                hello = {"kind": "hello", "token": self.token}
                if self.last_seen_id is not None:
                    hello["last_seen_id"] = self.last_seen_id
                await ws.send(json.dumps(hello))
                self.ws = ws
                self.open = True
                self.backoff = 1.0
                try:
                    async for raw in ws:
                        if self._stop.is_set():
                            return
                        try:
                            frame = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if frame.get("kind") == "error" and frame.get("code") == "unauthorized":
                            self.emit("登录已失效，请重新登录")
                            raise SystemExit(2)
                        self._on_frame(frame)
                except websockets.exceptions.ConnectionClosedError:
                    # Remote closed with an abnormal code (e.g. the gateway's
                    # bare 4401 for an expired token); the code is checked
                    # after the connection is fully closed.
                    pass
                close_code = ws.close_code
        finally:
            self.open = False
            self.ws = None
        # Remote closed the connection without an error frame: the server
        # rejects pre-auth with a bare close code (docs/04). 4401 = token
        # invalid/expired — retrying can never succeed, so stop like the
        # error-frame path instead of looping forever.
        if close_code == 4401:
            self.emit("登录已失效，请重新登录")
            raise SystemExit(2)

    async def run_ws(self) -> None:
        while not self._stop.is_set():
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except SystemExit:
                raise
            except Exception:
                if self.pending_sends:
                    self.emit(f"[断线] {len(self.pending_sends)} 条消息未确认，不会自动重发")
                    self.pending_sends.clear()
            # A clean return means the server closed the connection (pre-auth
            # reject or normal shutdown). Back off here too — otherwise a
            # server-side reject turns into a zero-delay reconnect loop.
            if self._stop.is_set():
                return
            await asyncio.sleep(self.backoff)
            self.backoff = min(self.backoff * 2, 30.0)

    async def run_stdin(self) -> None:
        loop = asyncio.get_running_loop()

        async def read_line() -> str | None:
            # input() raises EOFError on Ctrl-D; a bare Enter is an empty string
            try:
                return await loop.run_in_executor(None, self.input_fn)
            except EOFError:
                return None

        self.out("> ")
        while not self._stop.is_set():
            line = await read_line()
            if line is None:  # EOF (Ctrl-D)
                break
            if not line.strip():  # empty line: just redraw the prompt
                self.out("> ")
                continue
            keep_going = self.handle_line(line)
            if not keep_going:
                break
            self.out("> ")
        self.stop()

    def stop(self) -> None:
        self._stop.set()
        self.open = False
        if self.ws is not None:
            asyncio.ensure_future(self.ws.close())