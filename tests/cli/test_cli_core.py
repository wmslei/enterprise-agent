import stat

from clients.cli import net
from clients.cli.core import (
    Action, CardBoard, PendingCard, parse_command, render_card, sanitize,
)


# --- C-20: sanitizing -----------------------------------------------------------

def test_sanitize_strips_ansi_and_controls_keeps_newline_tab():
    dirty = "\x1b[2J\x1b[1;31m红色\x1b[0m\t制表\n第二行\x07\x00\x1f尾"
    clean = sanitize(dirty)
    assert clean == "红色\t制表\n第二行尾"
    assert "\x1b" not in clean


def test_sanitize_strips_osc_hyperlink():
    assert sanitize("点\x1b]8;;http://evil\x07这里\x1b]8;;\x07完") == "点这里完"


# --- C-29: command parsing -------------------------------------------------------

def test_server_commands_are_plain_messages():
    for cmd in ("/unbind", "/stop"):
        c = parse_command(cmd)
        assert c.kind == "send"
        assert c.arg == cmd


def test_local_commands():
    assert parse_command(":quit").kind == "quit"
    assert parse_command(":y").kind == "choice" and parse_command(":Y").arg == 0
    assert parse_command(":n").arg == 1
    assert parse_command(":a 3").arg == 2
    assert parse_command(":history").arg == 20
    assert parse_command(":history 5").arg == 5
    assert parse_command(":history abc").kind == "unknown"
    assert parse_command(":a 0").kind == "unknown"  # 1-based only
    assert parse_command("普通消息").kind == "send"
    assert parse_command(":bogus").kind == "unknown"


# --- card board: :y/:n target the newest unresolved card (C-27) -------------------

def _card(ref: str, title: str) -> PendingCard:
    return PendingCard(
        message_ref=ref, action_token="tok", title=title, summary="",
        details=[("金额", "¥100")],
        actions=[Action("approve", "同意", "primary"), Action("reject", "拒绝", "danger")],
        expires_at=None,
    )


def test_choice_targets_newest_unresolved():
    board = CardBoard()
    board.add(_card("r1", "旧卡片"))
    board.add(_card("r2", "新卡片"))
    board.resolve("r1", "success", "已同意")
    target = board.target(0)
    assert target is not None and target.message_ref == "r2"


def test_confirm_echo_mentions_count_when_multiple():
    board = CardBoard()
    board.add(_card("r1", "卡片一"))
    board.add(_card("r2", "卡片二"))
    echo = __import__("clients.cli.core", fromlist=["confirm_echo"]).confirm_echo(
        board, board.cards[-1], board.cards[-1].actions[0])
    assert "卡片二" in echo and "2 张未处理" in echo


def test_render_card_contains_sanitized_fields():
    card = _card("r1", "审批：\x1b[31m恶意标题\x1b[0m")
    out = render_card(card)
    assert "\x1b" not in out
    assert "恶意标题" in out and "[1] 同意" in out and "[2] 拒绝" in out


# --- C-28: danger buttons need second confirmation --------------------------------

def test_danger_confirm_no_means_no_send():
    from clients.cli.net import Api, Session

    out: list[str] = []
    board = CardBoard()
    board.add(_card("r1", "危险卡片"))
    session = Session(Api("http://x"), "tok", board, out=out.append,
                      input_fn=lambda: "", confirm_fn=lambda q: False)
    ok = session._choose(1)  # index 1 = danger button
    assert ok is True
    assert any("已取消" in t for t in out)
    assert board.cards[0].click_pending is False  # no action frame was armed


def test_danger_confirm_yes_sends_but_offline_guard():
    from clients.cli.net import Api, Session

    out: list[str] = []
    board = CardBoard()
    board.add(_card("r1", "危险卡片"))
    session = Session(Api("http://x"), "tok", board, out=out.append,
                      input_fn=lambda: "", confirm_fn=lambda q: True)
    session._choose(1)
    # ws is None (never connected): send_action must be a no-op, not a crash
    assert any("未连接" in t for t in out)
    assert board.cards[0].click_pending is False


# --- C-23: token file is 0600 ------------------------------------------------------

def test_token_file_permissions(tmp_path):
    path = tmp_path / "sub" / "cli.json"
    net.save_token({"token": "t", "user": "u"}, path)
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600
    assert net.load_token(path) == {"token": "t", "user": "u"}
    net.clear_token(path)
    assert net.load_token(path) is None


def test_ws_url_derivation():
    assert net.ws_url("http://localhost:8002") == "ws://localhost:8002/chat/ws"
    assert net.ws_url("https://example.com/") == "wss://example.com/chat/ws"