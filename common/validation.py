"""Concise validation-error summaries for model-facing tool errors.

The raw ValidationError dump is too verbose for a tool result, and a bare
"invalid arguments" gives the model nothing to self-correct from (it cannot
tell a missing field from an unknown one). This produces a short
"field: reason；field: reason" string instead.
"""

from pydantic import ValidationError


def validation_error_summary(exc: ValidationError, limit: int = 3) -> str:
    errors = exc.errors()
    parts = []
    for err in errors[:limit]:
        loc = ".".join(str(x) for x in err.get("loc", ())) or "<root>"
        parts.append(f"{loc}: {err.get('msg', 'invalid')}")
    if len(errors) > limit:
        parts.append(f"…另有 {len(errors) - limit} 处")
    return "；".join(parts)