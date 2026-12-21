from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel

from agent_core.llm.base import ToolSpec


@dataclass
class ToolContext:
    """Built per run; carries only what GENERAL tools may see. Business tools (Phase B)
    go through the MCP host and never touch ToolContext."""
    run_id: str
    context: dict | None  # inbound context, passed back verbatim when replying


@dataclass
class Tool:
    name: str
    description: str
    args: type[BaseModel]
    risk: Literal["read", "propose", "write"]
    handler: Callable[[ToolContext, BaseModel], Awaitable[dict]]

    def spec(self) -> ToolSpec:
        schema = self.args.model_json_schema()
        schema.pop("title", None)
        return ToolSpec(self.name, self.description, schema)


class Registry:
    def __init__(self, tools: list[Tool]):
        self._tools = {t.name: t for t in tools}

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def specs(self) -> list[ToolSpec]:
        return [t.spec() for t in self._tools.values()]
