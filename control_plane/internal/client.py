import httpx

from control_plane.errors import InternalError, OAuthRejected, Unavailable
from control_plane.config import Settings


class OAuthClient:
    """Calls the internal system's token endpoints with the core's client credentials."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.s = settings
        self.http = http

    async def _post(self, path: str, data: dict) -> httpx.Response:
        data = {**data, "client_id": self.s.oauth_client_id, "client_secret": self.s.oauth_client_secret}
        try:
            return await self.http.post(f"{self.s.internal_api_url}{path}", data=data)
        except httpx.HTTPError as e:
            raise Unavailable(f"{type(e).__name__}") from e

    async def exchange_code(self, code: str) -> dict:
        r = await self._post("/oauth/token", {"grant_type": "authorization_code", "code": code,
                                              "redirect_uri": self.s.oauth_redirect_uri})
        return self._token_result(r)

    async def refresh(self, refresh_token: str) -> dict:
        r = await self._post("/oauth/token", {"grant_type": "refresh_token", "refresh_token": refresh_token})
        return self._token_result(r)

    async def revoke(self, token: str) -> None:
        await self._post("/oauth/revoke", {"token": token})

    @staticmethod
    def _token_result(r: httpx.Response) -> dict:
        if r.status_code == 200:
            return r.json()
        if r.status_code >= 500:
            raise Unavailable(status=r.status_code)
        raise OAuthRejected(r.text[:200])


class InternalClient:
    """Factory for per-user API clients. Tokens are injected here and never reach tools or prompts."""

    def __init__(self, settings: Settings, vault, http: httpx.AsyncClient):
        self.s = settings
        self.vault = vault
        self.http = http

    def for_user(self, agent_user_id: str) -> "UserInternal":
        return UserInternal(self, agent_user_id)

    async def me_with_token(self, access_token: str) -> dict:
        """Used during binding, before the token is stored."""
        return await self._send("GET", "/api/me", access_token)

    async def _send(self, method: str, path: str, token: str, *, json=None, params=None, headers=None):
        try:
            r = await self.http.request(
                method, f"{self.s.internal_api_url}{path}", json=json, params=params,
                headers={"Authorization": f"Bearer {token}", **(headers or {})},
            )
        except httpx.HTTPError as e:
            raise Unavailable(type(e).__name__) from e
        if r.status_code >= 500:
            raise Unavailable(status=r.status_code)
        if r.status_code >= 400:
            body = {}
            try:
                body = r.json().get("error", {})
            except Exception:
                pass
            if not isinstance(body, dict):
                body = {"code": str(body)}
            raise InternalError(r.status_code, body.get("code", "error"), body.get("message", ""),
                                body.get("details", {}))
        return r.json()


class UserInternal:
    def __init__(self, client: InternalClient, agent_user_id: str):
        self.c = client
        self.agent_user_id = agent_user_id

    async def request(self, method: str, path: str, **kw):
        from control_plane.errors import AuthorizationLost

        uid = self.agent_user_id
        token = await self.c.vault.get_access_token(uid)
        try:
            return await self.c._send(method, path, token, **kw)
        except InternalError as e:
            if e.status != 401:
                raise
        await self.c.vault.refresh(uid, stale_access=token)  # raises AuthorizationLost when refresh fails
        token = await self.c.vault.get_access_token(uid)
        try:
            return await self.c._send(method, path, token, **kw)
        except InternalError as e:
            if e.status != 401:
                raise
            await self.c.vault.revoke(uid)
            raise AuthorizationLost(uid) from e

    async def me(self) -> dict:
        return await self.request("GET", "/api/me")

    async def search_docs(self, query: str, top_k: int = 5) -> dict:
        return await self.request("POST", "/api/docs/search", json={"query": query, "top_k": top_k})

    async def get_doc(self, doc_id: str) -> dict:
        return await self.request("GET", f"/api/docs/{doc_id}")

    async def list_approvals(self, role: str = "approver", status: str | None = "pending") -> dict:
        params = {"role": role, "limit": 50}
        if status:
            params["status"] = status
        return await self.request("GET", "/api/approvals", params=params)

    async def get_approval(self, approval_id: str) -> dict:
        return await self.request("GET", f"/api/approvals/{approval_id}")

    async def create_approval(self, type_: str, title: str, reason: str = "",
                              amount: float | None = None) -> dict:
        return await self.request(
            "POST", "/api/approvals",
            json={"type": type_, "title": title, "reason": reason, "amount": amount},
        )

    async def update_approval(self, approval_id: str, *, title: str | None = None,
                              reason: str | None = None, amount: float | None = None) -> dict:
        return await self.request("PATCH", f"/api/approvals/{approval_id}",
                                  json={"title": title, "reason": reason, "amount": amount})

    async def withdraw_approval(self, approval_id: str) -> dict:
        return await self.request("POST", f"/api/approvals/{approval_id}/withdraw")

    async def decide(self, approval_id: str, decision: str, version: int, comment: str | None,
                     idempotency_key: str) -> dict:
        return await self.request(
            "POST", f"/api/approvals/{approval_id}/decision",
            json={"decision": decision, "version": version, "comment": comment},
            headers={"Idempotency-Key": idempotency_key},
        )
