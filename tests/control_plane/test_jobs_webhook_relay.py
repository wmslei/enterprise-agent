"""Job callback relay tests (docs/12 §7.6, docs/14 T3): callbacks are pushed
to the control-plane edge; the hub verifies the shared secret and forwards
verbatim to agent_core's intranet endpoint, passing its response semantics
(200/400/401/404/409) through untouched."""

import httpx
import pytest

from tests.control_plane.conftest import JOB_WEBHOOK_SECRET

pytestmark = pytest.mark.anyio

BODY = {"job_id": "job_abc123", "kind": "video", "out_job_id": "task_1",
        "status": "succeeded", "result": {"answer": "42"}}


async def _post(client, body=None, secret=JOB_WEBHOOK_SECRET):
    headers = {"X-Webhook-Secret": secret} if secret is not None else {}
    return await client.post("/webhooks/jobs",
                             json=body if body is not None else BODY, headers=headers)


async def test_relays_valid_callback(hub_client, fake_agent):
    r = await _post(hub_client)
    assert r.status_code == 200
    assert r.json() == {"ok": True}  # agent_core's response passes through verbatim
    assert len(fake_agent.job_callbacks) == 1
    headers, received = fake_agent.job_callbacks[0]
    assert headers["x-webhook-secret"] == JOB_WEBHOOK_SECRET  # secret forwarded verbatim
    assert received == BODY


async def test_rejects_bad_secret(hub_client, fake_agent):
    r = await _post(hub_client, secret="wrong-secret")
    assert r.status_code == 401
    assert fake_agent.job_callbacks == []  # never reaches agent_core


async def test_rejects_missing_secret(hub_client, fake_agent):
    r = await _post(hub_client, secret=None)
    assert r.status_code == 401
    assert fake_agent.job_callbacks == []


async def test_passthrough_agent_error_status(hub_client, fake_agent):
    fake_agent.job_callback_status = 409
    fake_agent.job_callback_body = {"error": {"code": "webhook_disabled"}}
    r = await _post(hub_client, body={"kind": "video", "out_job_id": "task_2", "status": "succeeded"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "webhook_disabled"


async def test_agent_unavailable_502(hub, hub_client):
    async def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("agent down", request=request)

    original = hub.agent_http
    tmp = httpx.AsyncClient(transport=httpx.MockTransport(_down))
    hub.agent_http = tmp
    try:
        r = await _post(hub_client)
        assert r.status_code == 502
        assert r.json()["error"]["code"] == "agent_unavailable"
    finally:
        hub.agent_http = original
        await tmp.aclose()