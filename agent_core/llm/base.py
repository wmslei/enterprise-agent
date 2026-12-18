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
class LLMResponse:
    text: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMError(Exception):
    pass


class LLMClient(Protocol):
    async def chat(self, messages: list[dict], tools: list[ToolSpec]) -> LLMResponse:
        """Cancellation is by asyncio task cancellation; implementations must not swallow CancelledError."""
        ...
