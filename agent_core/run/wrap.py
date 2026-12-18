import re
import secrets

MAX_TOOL_RESULT = 8 * 1024
_MARKER = re.compile(r"<<\s*(END|DATA)\b", re.IGNORECASE)


def new_nonce() -> str:
    return secrets.token_hex(8)


def wrap_data(nonce: str, source: str, content: str, trust: str = "low", limit: int = MAX_TOOL_RESULT) -> str:
    """Wrap untrusted content in a nonce-tagged block; marker-like text inside is neutralized."""
    if len(content) > limit:
        content = content[:limit] + "…[truncated]"
    content = _MARKER.sub(lambda m: "<\u200b<" + m.group(1), content)
    return f"<<DATA nonce={nonce} source={source} trust={trust}>>\n{content}\n<<END nonce={nonce}>>"
