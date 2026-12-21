"""Client for the agent command plane (docs/07 §3). Bearer K_TO_AGENT on every call."""

import json

import httpx

from control_plane.config import Settings
from control_plane.errors import Unavailable
from common.models import AgentMessageIn


class AgentClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.s = settings
        self.http = http

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.s.k_to_agent}", "Content-Type": "application/json"}

    async def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode() if body is not None else None
        try:
            r = await self.http.request(method, f"{self.s.agent_api_url}{path}", content=raw,
                                        headers=self._headers())
        except httpx.HTTPError as e:
            raise Unavailable(type(e).__name__) from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        return r.status_code, data

    async def post_message(self, session_id: str, message: AgentMessageIn) -> tuple[int, dict]:
        return await self._call("POST", f"/sessions/{session_id}/messages",
                                message.model_dump(mode="json"))

    async def delete_session(self, session_id: str) -> tuple[int, dict]:
        return await self._call("DELETE", f"/sessions/{session_id}")

    async def get_session(self, session_id: str) -> tuple[int, dict]:
        return await self._call("GET", f"/sessions/{session_id}")

    async def get_run(self, run_id: str) -> tuple[int, dict]:
        return await self._call("GET", f"/runs/{run_id}")

    async def get_events(self, run_id: str, after_seq: int = 0) -> tuple[int, dict]:
        return await self._call("GET", f"/runs/{run_id}/events?after_seq={after_seq}")