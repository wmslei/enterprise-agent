"""GENERAL tools only (docs/07 §5.3).

The 9 business tools moved to the control-plane MCP server in Phase B; their
descriptions are preserved there verbatim.
"""

from datetime import datetime

from pydantic import BaseModel

from agent_core.tools.registry import Registry, Tool
from common import clock


class NoArgs(BaseModel):
    pass


async def get_current_time(ctx, args: NoArgs) -> dict:
    return {"time": datetime.fromtimestamp(clock.now()).isoformat(timespec="seconds")}


def build_registry() -> Registry:
    return Registry([
        Tool(name="get_current_time", description="获取服务器当前时间（ISO 8601）。",
             args=NoArgs, risk="read", handler=get_current_time),
    ])
