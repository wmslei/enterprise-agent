"""Shared tool scaffolding (docs/10 §8.1). One module per system; registries
aggregate in build_tools(). Tool names/descriptions/arg schemas are the agent-side
contract and must not change without an agent_core coordination note."""

from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

from pydantic import BaseModel

from control_plane.errors import InternalError


class NoArgs(BaseModel):
    pass


@dataclass
class CallRequest:
    args: BaseModel
    run_id: str
    context: dict | None  # inbound message context, only used for reply routing of cards


Handler = Callable[["Hub", "ResolvedUser", CallRequest], Awaitable[dict]]


@dataclass
class Tool:
    name: str
    description: str
    args: type[BaseModel]
    risk: Literal["read", "propose", "write"]
    system: str  # which internal system this tool talks to (docs/10 §8)
    handler: Handler


def _denied(e: InternalError) -> dict:
    if e.status in (403, 404):
        return {"error": "没有权限或不存在"}
    return {"error": f"内部系统返回错误：{e.code}"}
