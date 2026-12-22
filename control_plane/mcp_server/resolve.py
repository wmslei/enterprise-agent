"""MCP session resolution (docs/08 §5.2).

X-Session-Id → agent_user_id, then a LIVE user-level check on every call.
The session→user mapping may be cached for the lifetime of a run (keyed by
X-Run-Id); checks are NEVER cached so revocation takes effect on the next
tool call. Any failed step raises AuthorizationLost, which the router turns
into the structured -32001 error the agent handles deterministically.

Per-system vault status is NOT checked here (docs/10 §8.1): tools declare
their system and the router checks vault.status(uid, tool.system) at dispatch.
"""

from collections import OrderedDict
from dataclasses import dataclass

from control_plane.errors import AuthorizationLost

_MAX_CACHED_RUNS = 1000


@dataclass
class ResolvedUser:
    agent_user_id: str
    run_id: str


class Resolver:
    def __init__(self, hub):
        self.hub = hub
        self._run_cache: OrderedDict[str, str] = OrderedDict()  # run_id -> agent_user_id

    async def resolve(self, session_id: str, run_id: str) -> ResolvedUser:
        uid = self._run_cache.get(run_id)
        if uid is None:
            uid = await self.hub.sessions.by_session(session_id)
            if not uid:
                raise AuthorizationLost(session_id)
            self._cache(run_id, uid)
        # live user-level check, never cached (docs/08 §5.2/§7.3)
        if await self.hub.identity.status(uid) != "active":
            raise AuthorizationLost(uid)
        return ResolvedUser(agent_user_id=uid, run_id=run_id)

    def _cache(self, run_id: str, uid: str) -> None:
        self._run_cache[run_id] = uid
        self._run_cache.move_to_end(run_id)
        while len(self._run_cache) > _MAX_CACHED_RUNS:
            self._run_cache.popitem(last=False)