"""CLI entry point: `uv run python -m clients.cli --server http://localhost:8002`."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

from .core import CardBoard
from .net import DEFAULT_SERVER, Api, Session, clear_token, load_token, save_token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="clients.cli", description="企业 agent 命令行客户端")
    parser.add_argument("--server", default=None, help="adapter 地址（默认 $(CHAT_SERVER) 或 http://localhost:8002）")
    parser.add_argument("--user", default=None, help="渠道账号")
    parser.add_argument("--logout", action="store_true", help="退出登录：服务端会话立即失效并删除本地 token")
    args = parser.parse_args(argv)

    import os
    server = (args.server or os.environ.get("CHAT_SERVER") or DEFAULT_SERVER).rstrip("/")

    if args.logout:
        session_data = load_token()
        if session_data and session_data.get("token"):
            try:
                Api(server).logout(session_data["token"])  # 服务端会话立即失效
            except Exception:
                pass  # 尽力而为：服务端失败也删本地
        clear_token()
        print("已退出登录")
        return 0

    session_data = load_token()
    api = Api(server)

    token = session_data.get("token") if session_data else None
    username = args.user or (session_data or {}).get("user")
    if not token or not username:
        token, username = _interactive_login(api, args.user)
        if not token:
            return 1
        save_token({"token": token, "user": username})

    board = CardBoard()
    session = Session(api, token, board, out=lambda s: sys.stdout.write(s + "\n" if not s.endswith(("> ", "\n")) else s),
                      input_fn=lambda: input())

    print(f"已登录：{username}（{server}）。输入消息回车发送；本地命令以 : 开头（:help 查看全部）")

    async def amain() -> None:
        ws_task = asyncio.create_task(session.run_ws())
        stdin_task = asyncio.create_task(session.run_stdin())
        done, pend = await asyncio.wait({ws_task, stdin_task}, return_when=asyncio.FIRST_COMPLETED)
        session.stop()
        for t in pend:
            t.cancel()
        await asyncio.gather(*pend, return_exceptions=True)
        for t in done:
            t.result()  # propagate auth failures / crashes instead of swallowing

    try:
        asyncio.run(amain())
    except (KeyboardInterrupt, SystemExit) as e:
        if isinstance(e, SystemExit) and e.code not in (0, None):
            clear_token()
            return int(e.code)
    return 0


def _interactive_login(api: Api, username: str | None) -> tuple[str | None, str | None]:
    print("首次使用，需要登录或注册（账号即 chat 渠道账号）。")
    mode = input("登录还是注册？[l/r] ").strip().lower()
    username = username or input("账号: ").strip()
    password = getpass.getpass("密码（不回显）: ")  # C-25
    try:
        if mode.startswith("r"):
            api.register(username, password)
            print("注册成功")
        data = api.login(username, password)
        return data["token"], username
    except Exception as e:
        print(f"登录/注册失败: {e}", file=sys.stderr)
        return None, None


if __name__ == "__main__":
    sys.exit(main())