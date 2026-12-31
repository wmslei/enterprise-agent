"""Panel job-router client (docs/14 T3: single panel endpoint).

One client for the single panel endpoint, built by JobManager.client() from
the agent's JOB_URL/JOB_TOKEN settings (docs/14 T3). Same auth shape as the MCP
host: Bearer <token> + X-Session-Id/X-Run-Id. Authorization errors reuse the
MCP host exception types so the run loop's handling (docs/07 §4.1, docs/12
§7.5) is identical for tools and job submits. Everything else surfaces as
JobError; callers decide between a model-visible tool error and a
poll-retryable condition.
"""

import logging

import httpx

from agent_core.mcp.host import MCPAuthorizationLost, MCPAuthorizationRequired

log = logging.getLogger("agent_core")


class JobError(Exception):
    """Panel job-router failure that is not an authorization problem.

    `status` is the HTTP status (0 = transport failure); `code` mirrors the
    panel's {"error": ...} body.
    """

    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(f"jobs http {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class JobClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, token: str):
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _headers(self, session_id: str, run_id: str | None, agent_user_id: str | None = None,
                 tenant_id: str | None = None) -> dict:
        h = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        if session_id:
            h["X-Session-Id"] = session_id
        if run_id:  # polling passes the origin run (docs/12 §7.2)
            h["X-Run-Id"] = run_id
        if agent_user_id:  # docs/13 §5.4: the panel resolves the user from this header
            h["X-Agent-User-Id"] = agent_user_id
        if tenant_id:  # docs/14 T1: same trust anchor as X-Agent-User-Id
            h["X-Tenant-Id"] = tenant_id
        return h

    async def _request(self, method: str, path: str, session_id: str, run_id: str | None,
                       *, stage: str, params: dict | None = None, json: dict | None = None,
                       agent_user_id: str | None = None, tenant_id: str | None = None) -> dict:
        try:
            r = await self.http.request(method, f"{self.base_url}{path}",
                                        headers=self._headers(session_id, run_id, agent_user_id,
                                                              tenant_id),
                                        params=params, json=json)
        except httpx.HTTPError as e:
            raise JobError(0, "unavailable", type(e).__name__) from e
        if r.status_code < 400:
            return r.json() if r.content else {}
        self._raise(r, stage)

    def _raise(self, r: httpx.Response, stage: str) -> None:
        try:
            body = r.json()
        except ValueError:
            body = {}
        code = body.get("error") or f"http_{r.status_code}"
        if r.status_code == 403 and code == "authorization_lost":
            raise MCPAuthorizationLost(stage, body.get("data"))
        if r.status_code == 403 and code == "authorization_required":
            raise MCPAuthorizationRequired(stage, body)  # gate payload relayed verbatim
        raise JobError(r.status_code, code, str(body.get("message", "")))

    async def kinds(self, session_id: str, run_id: str, agent_user_id: str | None = None,
                    tenant_id: str | None = None) -> list[dict]:
        """Capability catalog for the resolved user, already permission-filtered
        by the panel (docs/12 §7.3)."""
        body = await self._request("GET", "/kinds", session_id, run_id, stage="jobs_kinds",
                                   agent_user_id=agent_user_id, tenant_id=tenant_id)
        return body.get("kinds") or []

    async def submit(self, session_id: str, run_id: str, kind: str, args: dict,
                     job_id: str, agent_user_id: str | None = None,
                     tenant_id: str | None = None) -> dict:
        """`job_id` is agent_core's local job id, generated BEFORE the submit
        and handed to the job server, which echoes it back on status responses
        and webhook callbacks (docs/12 §7.4) — the callback then correlates by
        primary key instead of guessing from the external handle."""
        return await self._request("POST", "/submit", session_id, run_id, stage="job_submit",
                                   json={"kind": kind, "args": args, "job_id": job_id},
                                   agent_user_id=agent_user_id, tenant_id=tenant_id)

    async def status(self, session_id: str, run_id: str, kind: str, out_job_id: str,
                     agent_user_id: str | None = None,
                     tenant_id: str | None = None) -> dict:
        return await self._request("GET", "/status", session_id, run_id, stage="job_poll",
                                   params={"kind": kind, "out_job_id": out_job_id},
                                   agent_user_id=agent_user_id, tenant_id=tenant_id)