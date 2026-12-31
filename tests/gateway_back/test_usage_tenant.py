"""docs/14 T4: usage attribution to the owning tenant and per-tenant quota.

record() stamps the tenant authoritatively from agent_users (not from the
event payload), and exceeded() enforces both the per-user daily quota and an
optional per-tenant total.
"""

from types import SimpleNamespace

import pytest

from gateway_back import bindings, db
from gateway_back.config import Settings
from gateway_back.usage import UsageService

pytestmark = pytest.mark.anyio


@pytest.fixture
async def env(tmp_path):
    settings = Settings(db_path=str(tmp_path / "back.db"), background=False)
    conn = await db.connect(settings.db_path)
    try:
        yield SimpleNamespace(settings=settings, conn=conn, usage=UsageService(conn, settings))
    finally:
        await conn.close()


async def _user(env, emp_no, tenant):
    return await bindings.find_or_create_by_emp_no(env.conn, emp_no, "用户", tenant)


async def test_record_stamps_tenant_from_agent_users(env):
    uid = await _user(env, "E_U1", "acme")
    await env.usage.record("evt_1", uid, "s1", "r1", {"input_tokens": 10, "output_tokens": 5})
    row = await db.fetchone(env.conn,
                            "SELECT tenant_id, input_tokens FROM usage_records WHERE event_id='evt_1'")
    assert row["tenant_id"] == "acme"
    assert row["input_tokens"] == 10


async def test_record_unknown_user_falls_back_to_default(env):
    await env.usage.record("evt_2", "u_ghost", "", "", {"input_tokens": 1})
    row = await db.fetchone(env.conn,
                            "SELECT tenant_id FROM usage_records WHERE event_id='evt_2'")
    assert row["tenant_id"] == "default"


async def test_tenant_day_tokens(env):
    u1 = await _user(env, "E_T1", "acme")
    u2 = await _user(env, "E_T2", "acme")
    u3 = await _user(env, "E_T3", "beta")
    await env.usage.record("e1", u1, "", "", {"input_tokens": 40, "output_tokens": 10})
    await env.usage.record("e2", u2, "", "", {"input_tokens": 20, "output_tokens": 10})
    await env.usage.record("e3", u3, "", "", {"input_tokens": 999})
    assert await env.usage.tenant_day_tokens("acme") == 80
    assert await env.usage.tenant_day_tokens("beta") == 999


async def test_tenant_quota_blocks_only_that_tenant(env):
    env.settings.tenant_daily_token_quotas = {"acme": 100}
    u1 = await _user(env, "E_T1", "acme")
    u2 = await _user(env, "E_T2", "acme")
    other = await _user(env, "E_T3", "beta")
    await env.usage.record("e1", u1, "", "", {"input_tokens": 40, "output_tokens": 10})
    await env.usage.record("e2", u2, "", "", {"input_tokens": 20, "output_tokens": 10})
    # acme total 80 < 100: no per-user quota configured -> nobody blocked
    assert not await env.usage.exceeded(u1, "acme")
    assert not await env.usage.exceeded(u2, "acme")
    # a third message pushes the tenant total to 130 >= 100 -> every acme user blocked
    await env.usage.record("e3", u1, "", "", {"input_tokens": 50})
    assert await env.usage.exceeded(u1, "acme")
    assert await env.usage.exceeded(u2, "acme")
    # other tenants are unaffected
    assert not await env.usage.exceeded(other, "beta")
    assert not await env.usage.exceeded(u1, None)  # default tenant has no quota


async def test_user_quota_still_applies(env):
    env.settings.daily_token_quota = 10
    uid = await _user(env, "E_T1", "acme")
    await env.usage.record("e1", uid, "", "", {"input_tokens": 10})
    assert await env.usage.exceeded(uid, "acme")