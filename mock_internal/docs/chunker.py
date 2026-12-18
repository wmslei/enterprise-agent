import re

MAX_CHARS = 500
MIN_CHARS = 120
OVERLAP = 50

_SPLIT = re.compile(r"\n\s*\n|\n(?=#)")


def chunk(content: str) -> list[str]:
    paras = [p.strip() for p in _SPLIT.split(content) if p.strip()]
    pieces: list[str] = []
    for p in paras:
        if len(p) <= MAX_CHARS:
            pieces.append(p)
        else:
            step = MAX_CHARS - OVERLAP
            pieces.extend(p[i : i + MAX_CHARS] for i in range(0, len(p), step) if p[i : i + MAX_CHARS].strip())
    out: list[str] = []
    buf = ""
    for p in pieces:
        if buf and len(buf) < MIN_CHARS and len(buf) + len(p) + 1 <= MAX_CHARS:
            buf += "\n" + p
        else:
            if buf:
                out.append(buf)
            buf = p
    if buf:
        out.append(buf)
    return out
