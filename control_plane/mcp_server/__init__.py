"""Control-plane MCP server (docs/08 §5): the business tool plane.

The agent is the only MCP client; every request carries the agent service
credential plus the X-Session-Id/X-Run-Id pair, from which the resolving user
is derived and authorization checked live on every call.
"""