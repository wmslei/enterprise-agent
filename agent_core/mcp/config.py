"""MCP host registry (docs/07 §5.1). v1: hardcode the control plane, one server.

`auth: session` connections always carry the triple:
Authorization: Bearer ${K_AGENT_MCP} + X-Session-Id + X-Run-Id.
The agent's whole job is to carry and pass through — never parse or store
user data from this plane.
"""

MCP_SERVERS = [
    {"name": "hub", "url_setting": "hub_mcp_url", "auth": "session"},
]

TOOL_PREFIX = "hub__"  # docs/05 §6.3: double underscore between server and tool name