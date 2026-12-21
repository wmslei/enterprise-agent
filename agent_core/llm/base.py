from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict  # JSON Schema sent to the model


@dataclass
class LLMUsage:
    """Token usage reported by the model provider (docs/05 §12.4)."""
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class LLMResponse:
    text: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: LLMUsage | None = None


class LLMError(Exception):
    pass


class LLMClient(Protocol):
    async def chat(self, messages: list[dict], tools: list[ToolSpec]) -> LLMResponse:
        """Cancellation is by asyncio task cancellation; implementations must not swallow CancelledError."""
        ...
