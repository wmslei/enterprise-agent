"""Client for gateway-front's ops API (back -> front), signed K_BACK_TO_FRONT
(docs/13 §5.1). Send payloads carry resolved targets; front routes reply-mode
messages by conversation_id and falls back to targets."""

import json

import httpx

from gateway_back.config import Settings
from gateway_back.errors import Unavailable
from common import signing


class FrontClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.s = settings
        self.http = http

    async def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode() if body is not None else b""
        headers = {"Content-Type": "application/json", **signing.make_headers(self.s.k_back_to_front, raw)}
        try:
            r = await self.http.request(method, f"{self.s.front_api_url}{path}", content=raw, headers=headers)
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

    async def purge_conversations(self, channel: str, channel_user_id: str) -> tuple[int, dict]:
        """Drop the identity's conversation routes (called after unbind / disable)."""
        return await self._call("POST", "/conversations/purge",
                                {"channel": channel, "channel_user_id": channel_user_id})