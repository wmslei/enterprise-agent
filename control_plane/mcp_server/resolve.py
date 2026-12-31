"""MCP/Jobs request resolution (docs/13 §5.4).

agent_core passes X-Agent-User-Id on every tool-plane request (it learned the
id from the inbound event context); the panel uses it directly. There is no
session lookup and no user-status check here: gateway-back gates every inbound
message and action click before a run can start, and the per-system vault gate
lives in the routers (docs/10 §8.1). A missing header means the request cannot
be attributed and raises AuthorizationLost, which the routers turn into the
structured error the agent handles deterministically.
"""

from dataclasses import dataclass

from control_plane.errors import AuthorizationLost


@dataclass
class ResolvedUser:
    agent_user_id: str
    run_id: str


class Resolver:
    def __init__(self, hub):
        self.hub = hub

    async def resolve(self, agent_user_id: str | None, run_id: str) -> ResolvedUser:
        if not agent_user_id:
            raise AuthorizationLost(run_id or "unknown")
        return ResolvedUser(agent_user_id=agent_user_id, run_id=run_id)