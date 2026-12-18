"""Pure logic for the CLI client: sanitizing, card rendering, commands.

Kept framework-free and IO-free so tests can drive it directly (docs/04 §6.1).
Untrusted content rules (docs/00 §4.2): titles/summaries/detail values are
plain text; ANSI escapes and C0 control characters are stripped before any
terminal output (C-20).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

# CSI sequences (colors, erase), OSC sequences (hyperlinks/titles), and other
# two-byte escapes. Kept deliberately simple: strip anything starting with ESC.
_ANSI_RE = re.compile(
    r"""
    \x1b \[ [0-9;?]* [ -/]* [@-~]   # CSI
    | \x1b \] [^\x07\x1b]* (\x07|\x1b\\)  # OSC ... BEL or ST
    | \x1b [@-Z\\-_]                # other escapes
    """,
    re.VERBOSE,
)
# C0 controls except \t (0x09) and \n (0x0a); plus DEL.
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize(text: str) -> str:
    """Strip ANSI escapes and control chars, keep newlines/tabs (C-20)."""
    return _CTRL_RE.sub("", _ANSI_RE.sub("", text))


@dataclass(frozen=True)
class Action:
    id: str
    label: str
    style: str = ""


@dataclass
class PendingCard:
    message_ref: str
    action_token: str
    title: str
    summary: str
    details: list[tuple[str, str]]
    actions: list[Action]
    expires_at: float | None
    resolved: bool = False
    click_pending: bool = False


@dataclass
class Command:
    kind: str  # quit | help | history | choice | logout | send | unknown
    arg: object = None


def parse_command(line: str) -> Command:
    """:quit / :help / :logout / :history [n] / :y / :n / :a <N>; anything else is a message.

    Server commands like /unbind or /stop are NOT local commands: they are
    sent through as ordinary messages (C-29).
    """
    stripped = line.strip()
    if not stripped:
        return Command("empty")
    if not stripped.startswith(":"):
        return Command("send", stripped)
    parts = stripped[1:].split()
    name = parts[0].lower() if parts else ""
    if name == "quit":
        return Command("quit")
    if name == "help":
        return Command("help")
    if name == "history":
        n = 20
        if len(parts) > 1:
            try:
                n = max(1, int(parts[1]))
            except ValueError:
                return Command("unknown", ":history 需要一个数字参数")
        return Command("history", n)
    if name == "y":
        return Command("choice", 0)
    if name == "logout":
        return Command("logout")
    if name == "n":
        return Command("choice", 1)
    if name == "a":
        if len(parts) > 1 and parts[1].isdigit() and int(parts[1]) >= 1:
            return Command("choice", int(parts[1]) - 1)
        return Command("unknown", "用法: :a <序号>（从 1 开始）")
    return Command("unknown", f"未知命令 :{name}（可用: :help :quit :logout :history :y :n :a）")


@dataclass
class CardBoard:
    """Tracks confirmation cards; :y/:n act on the newest unresolved one."""

    cards: list[PendingCard] = field(default_factory=list)

    def add(self, card: PendingCard) -> None:
        self.cards.append(card)

    def resolve(self, message_ref: str, status: str, text: str) -> PendingCard | None:
        for card in reversed(self.cards):
            if card.message_ref == message_ref:
                card.resolved = True
                card.click_pending = False
                return card
        return None

    @property
    def unresolved(self) -> list[PendingCard]:
        return [c for c in self.cards if not c.resolved]

    def target(self, index: int) -> PendingCard | None:
        """The index-th button of the newest unresolved card."""
        pending = self.unresolved
        if not pending:
            return None
        card = pending[-1]
        return card if 0 <= index < len(card.actions) else None


def render_card(card: PendingCard, now: float | None = None) -> str:
    """Box-drawn confirmation card (docs/04 §3.3), all text sanitized."""
    lines = [f"┌ {sanitize(card.title)} " + "─" * 10]
    if card.summary:
        lines.append(f"│ {sanitize(card.summary)}")
    for label, value in card.details:
        lines.append(f"│ {sanitize(label)}：{sanitize(value)}")
    if card.expires_at is not None:
        now = now if now is not None else time.time()
        left_min = max(0, round((card.expires_at - now) / 60))
        lines.append(f"│ 剩余 {left_min} 分钟" if left_min > 0 else "│ 已超时（以服务端判定为准）")
    buttons = "   ".join(f"[{i + 1}] {sanitize(a.label)}" for i, a in enumerate(card.actions))
    lines.append(f"│ {buttons}")
    lines.append("└ 输入 :y 同意 / :n 拒绝（或 :a <序号>）")
    return "\n".join(sanitize(line) for line in lines)


def confirm_echo(board: "CardBoard", card: PendingCard, action: Action) -> str:
    """Echo shown before executing a choice so users don't hit old cards (C-27)."""
    note = ""
    n = len(board.unresolved)
    if n > 1:
        note = f"（当前有 {n} 张未处理卡片，作用于最新一张）"
    return f"将对「{sanitize(card.title)}」执行：{sanitize(action.label)}{note}"