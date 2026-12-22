"""Tool registry aggregation (docs/10 §8.1): one module per system."""

from control_plane.mcp_server.tools.base import CallRequest, NoArgs, Tool, _denied
from control_plane.mcp_server.tools.hr import TOOLS as HR_TOOLS
from control_plane.mcp_server.tools.oa import TOOLS as OA_TOOLS

__all__ = ["CallRequest", "NoArgs", "Tool", "_denied", "build_tools"]


def build_tools() -> list[Tool]:
    return [*OA_TOOLS, *HR_TOOLS]
