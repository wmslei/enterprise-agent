"""docs/14 T1: X-Tenant-Id reaches both tool planes with the same trust
anchor as X-Agent-User-Id — and is omitted entirely when the run carries no
tenant (header absence stays untrusted; the panel enforces in T2+)."""

import httpx
import pytest

from agent_core.jobs.client import JobClient
from agent_core.mcp.host import MCPConnection

pytestmark = pytest.mark.anyio


def _recording_client(seen, body=None):
    def handler(request):
        seen.append(request.headers)
        return httpx.Response(200, json=body if body is not None
                              else {"jsonrpc": "2.0", "id": 1, "result": {}})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_mcp_connection_sends_tenant_header():
    seen = []
    conn = MCPConnection(_recording_client(seen), "http://mcp.test/mcp", "tok", "s1", "r1",
                         agent_user_id="u1", tenant_id="acme")
    await conn.initialize()
    assert seen
    for h in seen:
        assert h["x-tenant-id"] == "acme"
        assert h["x-agent-user-id"] == "u1"


async def test_mcp_connection_omits_tenant_header_when_unknown():
    seen = []
    conn = MCPConnection(_recording_client(seen), "http://mcp.test/mcp", "tok", "s1", "r1")
    await conn.initialize()
    assert all("x-tenant-id" not in h for h in seen)


async def test_job_client_sends_tenant_header():
    seen = []
    client = JobClient(_recording_client(seen, {"kinds": []}), "http://panel.test/jobs", "tok")
    await client.kinds("s1", "r1", agent_user_id="u1", tenant_id="acme")
    await client.submit("s1", "r1", "media", {}, "j1", agent_user_id="u1", tenant_id="acme")
    assert [h["x-tenant-id"] for h in seen] == ["acme", "acme"]
    assert all(h["x-agent-user-id"] == "u1" for h in seen)


async def test_job_client_omits_tenant_header_when_unknown():
    seen = []
    client = JobClient(_recording_client(seen, {"kinds": []}), "http://panel.test/jobs", "tok")
    await client.kinds("s1", "r1")
    assert all("x-tenant-id" not in h for h in seen)