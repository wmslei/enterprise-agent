"""Client for gateway-back's REST surface (panel -> back, docs/13 §5.5).

All user-facing messages now flow through gateway-back: replies, reauth/bind
notices and confirm cards (with run_id for card dedupe, docs/13 §7). Binding
state transitions (confirm/ensure) and lifecycle status also live there.
"""

import json

import httpx

from control_plane.config import Settings
from control_plane.errors import Unavailable
from common import signing
from common.ids import new_id


class BackClient:
    """Calls gateway-back, signed with K_PANEL_TO_BACK."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.s = settings
        self.http = http

    async def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode() if body is not None else b""
        headers = {"Content-Type": "application/json", **signing.make_headers(self.s.k_panel_to_back, raw)}
        try:
            r = await self.http.request(method, f"{self.s.back_api_url}{path}", content=raw, headers=headers)
        except httpx.HTTPError as e:
            raise Unavailable(type(e).__name__) from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        return r.status_code, data

    async def send(self, payload: dict) -> tuple[int, dict]:
        """POST /messages — a SendMessageRequest body (targets resolved by back)."""
        return await self._call("POST", "/messages", payload)

    async def notify(self, agent_user_id: str, kind: str, text: str,
                     force: bool = False) -> tuple[int, dict]:
        """POST /messages with notice meta — back rate-limits by (user, kind)
        and suppresses repeats inside notice_interval. Returns the back
        response; body carries queued=false when the notice was suppressed."""
        payload = {
            "msg_id": new_id("msg"), "to": agent_user_id,
            "message": {"type": "text", "text": text},
            "notice": {"kind": kind, "force": force},
            "delivery": {"mode": "push", "must_deliver": False},
        }
        return await self._call("POST", "/messages", payload)

    async def clear_notice(self, agent_user_id: str, kind: str) -> tuple[int, dict]:
        """POST /notices/clear — drop the rate-limit record after a failed
        OAuth flow so the next trigger re-notifies immediately."""
        return await self._call("POST", "/notices/clear",
                                {"agent_user_id": agent_user_id, "kind": kind})

    async def update_message(self, agent_user_id: str, msg_id: str, message: dict) -> tuple[int, dict]:
        """POST /messages/update — refresh a card by its original msg_id
        (back resolves message_ref/seq from its message_records)."""
        return await self._call("POST", "/messages/update",
                                {"agent_user_id": agent_user_id, "msg_id": msg_id, "message": message})

    async def confirm_binding(self, payload: dict) -> tuple[int, dict]:
        """POST /bindings/confirm (docs/13 §6 case b)."""
        return await self._call("POST", "/bindings/confirm", payload)

    async def ensure_binding(self, payload: dict) -> tuple[int, dict]:
        """POST /bindings/ensure (docs/13 §6 case a) -> {agent_user_id, display_name}."""
        return await self._call("POST", "/bindings/ensure", payload)

    async def lifecycle_status(self, payload: dict) -> tuple[int, dict]:
        """POST /lifecycle/status (docs/13 §5.5a)."""
        return await self._call("POST", "/lifecycle/status", payload)

    async def identity_status(self, agent_user_id: str) -> tuple[int, dict]:
        """GET /identity/status?agent_user_id= (approvals gate checks)."""
        return await self._call("GET", f"/identity/status?agent_user_id={agent_user_id}")