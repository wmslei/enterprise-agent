"""Agent-side MCP host (docs/07 §5): connect to the control-plane tool plane."""

from agent_core.mcp.config import TOOL_PREFIX, tool_model_name
from agent_core.mcp.host import MCPAuthorizationLost, MCPConnection, MCPError

__all__ = [
    "TOOL_PREFIX", "tool_model_name",
    "MCPAuthorizationLost", "MCPConnection", "MCPError",
]
