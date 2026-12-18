"""FTS5 pre-tokenisation: words for latin/digits, bigrams for CJK (docs/01 §6.3)."""

import re

_TOKEN = re.compile(r"[A-Za-z0-9_]+|[\u3400-\u4dbf\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for m in _TOKEN.findall(text):
        if "\u3400" <= m[0] <= "\u9fff":
            out.extend([m] if len(m) == 1 else (m[i : i + 2] for i in range(len(m) - 1)))
        else:
            out.append(m.lower())
    return out
