"""Client for the panel's webhook surface (back -> panel), signed K_BACK_TO_PANEL
(docs/13 §5.6). The action webhook is the one and only back -> panel call; every
other panel <-> back interaction is panel-initiated REST (see api.py, signed
K_PANEL_TO_BACK)."""

import json

import httpx

from gateway_back.config import Settings
from gateway_back.errors import Unavailable
from common import signing


class PanelClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.s = settings
        self.http = http

    async def action_invoked(self, payload: dict) -> tuple[int, dict]:
        """POST the ActionInvoked envelope to the panel's /webhooks/back (§5.6)."""
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json",
                   **signing.make_headers(self.s.k_back_to_panel, raw)}
        try:
            r = await self.http.post(self.s.panel_webhook_url, content=raw, headers=headers)
        except httpx.HTTPError as e:
            raise Unavailable(type(e).__name__) from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        return r.status_code, data