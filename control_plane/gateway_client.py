import json

import httpx

from control_plane.config import Settings
from control_plane.errors import Unavailable
from common import signing


class GatewayClient:
    """Calls the gateway module's operation API (C3), signed with K_HUB->CONN."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.s = settings
        self.http = http

    async def _call(self, method: str, path: str, body: dict) -> tuple[int, dict]:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json", **signing.make_headers(self.s.k_hub_to_gateway, raw)}
        try:
            r = await self.http.request(method, f"{self.s.gateway_api_url}{path}", content=raw, headers=headers)
        except httpx.HTTPError as e:
            raise Unavailable(type(e).__name__) from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        return r.status_code, data

    async def send(self, payload: dict) -> tuple[int, dict]:
        return await self._call("POST", "/messages", payload)

    async def update(self, message_ref: str, payload: dict) -> tuple[int, dict]:
        return await self._call("PUT", f"/messages/{message_ref}", payload)

    async def confirm_binding(self, payload: dict) -> tuple[int, dict]:
        return await self._call("POST", "/bindings/confirm", payload)

    async def unbind(self, payload: dict) -> tuple[int, dict]:
        return await self._call("POST", "/bindings/unbind", payload)
