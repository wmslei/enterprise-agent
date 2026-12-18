"""docs/00 §9 「消息与渠道无关性」: the core/common layers must never carry
channel-specific identifiers. Enforced statically (AST) over agent_core and
common source: no name, attribute, parameter or bare string literal may be a
channel-specific field (open_id/union_id/chat_id/feishu/lark/...)."""
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FORBIDDEN = {"open_id", "union_id", "chat_id",
             "feishu", "lark", "dingtalk", "wechat", "weixin"}


def _identifiers(node: ast.AST):
    if isinstance(node, ast.Attribute):
        yield node.attr
    elif isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.arg):
        yield node.arg
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value.strip().lower()


def test_core_and_common_have_no_channel_specific_fields():
    offenders = []
    for root in (REPO / "agent_core", REPO / "common"):
        for py in sorted(root.rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                for ident in _identifiers(node):
                    if ident.lower() in FORBIDDEN:
                        offenders.append(f"{py.relative_to(REPO)}:{node.lineno} {ident!r}")
    assert not offenders, "channel-specific fields leaked into core/common:\n" + "\n".join(offenders)


def test_models_only_expose_generic_addressing():
    """The wire models address a user by agent_user_id, never a channel handle."""
    from common import models
    fields = models.SendMessageRequest.model_fields
    assert "to" in fields and fields["to"].annotation is str
    assert not FORBIDDEN & {name.lower() for name in fields}