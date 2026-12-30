"""Live CLI session against the four-service harness (docs/04 §6.6 subset)."""
import asyncio
import tempfile

from clients.cli.core import CardBoard
from clients.cli.net import Api, Session
from tests.harness import FourServices


def test_cli_session_round_trip():
    with FourServices(tempfile.mkdtemp()) as svc:
        api = Api(svc.gateway_url)
        api.register("cliuser", "Passw0rd!xyz")
        token = api.login("cliuser", "Passw0rd!xyz")["token"]

        out: list[str] = []
        board = CardBoard()
        session = Session(api, token, board, out=out.append, input_fn=lambda: "")

        async def drive() -> None:
            ws_task = asyncio.create_task(session.run_ws())
            for _ in range(100):
                if session.open:
                    break
                await asyncio.sleep(0.1)
            assert session.open, "ws did not open"
            session.handle_line("你好，帮我看看差旅报销标准")
            for _ in range(150):  # up to 15s for the binding-guide reply
                if any("请点击链接" in t for t in out):
                    break
                await asyncio.sleep(0.1)
            session.handle_line(":history 10")
            session.stop()
            ws_task.cancel()
            await asyncio.gather(ws_task, return_exceptions=True)

        asyncio.run(drive())

        text = "\n".join(out)
        assert "绑定" in text, text
        assert "http" in text  # binding link inside the guide message
        assert session.last_seen_id is not None
        # history command printed something
        assert "对方" in text or "卡片" in text

def test_cli_ws_gives_up_on_4401_close():
    """Expired/invalid token: the gateway accepts then closes with a bare
    4401 (no error frame). The client must stop with SystemExit(2), not
    reconnect in a tight loop (regression: token expired overnight -> the
    gateway log filled with [accepted]/connection-open pairs)."""
    import websockets

    attempts = 0

    async def handler(ws):
        nonlocal attempts
        attempts += 1
        try:
            await ws.recv()  # hello frame
        except Exception:
            pass
        await ws.close(code=4401)

    async def main():
        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            api = Api(f"http://127.0.0.1:{port}")
            out: list[str] = []
            session = Session(api, "expired-token", CardBoard(),
                              out=out.append, input_fn=lambda: "")
            try:
                await asyncio.wait_for(session.run_ws(), timeout=10)
            except SystemExit as e:
                return e.code, out, attempts
            return None, out, attempts

    code, out, n = asyncio.run(main())
    assert code == 2
    assert any("登录已失效" in t for t in out)
    assert n == 1, f"client kept retrying after auth reject: {n} attempts"


def test_cli_ws_backs_off_on_clean_close():
    """Any other clean server-side close must also be rate-limited: a bare
    `async for` end used to return from _connect_once with no delay, so the
    reconnect loop spun at CPU speed."""
    import websockets

    attempts = 0

    async def handler(ws):
        nonlocal attempts
        attempts += 1
        try:
            await ws.recv()
        except Exception:
            pass
        await ws.close(code=1000)

    async def main():
        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            api = Api(f"http://127.0.0.1:{port}")
            session = Session(api, "tok", CardBoard(),
                              out=lambda _t: None, input_fn=lambda: "")
            task = asyncio.create_task(session.run_ws())
            await asyncio.sleep(2.5)  # attempts at ~0s and ~1s (backoff 1s->2s)
            session.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return attempts

    n = asyncio.run(main())
    assert 1 <= n <= 4, f"expected backoff-paced retries, got {n} attempts in 2.5s"
