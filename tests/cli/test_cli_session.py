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