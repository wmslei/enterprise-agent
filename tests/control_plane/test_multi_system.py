"""Multi-system identity tests, panel scope (docs/10 §5, §7, §8.3; docs/13 §6):
additional-system bind via notify_bind link, account conflict, per-system
webhooks, (system, uid) lookup scoping and the default bind system. The emp_no
merge itself lives in gateway-back's ensure (docs/13 §6) and is simulated by
FakeBack here."""

import re
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from control_plane import db
from mock_internal.config import SYSTEM_WEBHOOK_SECRETS
from tests.mock_internal.conftest import authorize_code

pytestmark = pytest.mark.anyio


async def _browser(env) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=env.client.app), base_url="http://hub")


async def _attach_via_link(env, uid: str, external_uid: str, system: str = "hr"):
    """Hub-initiated additional-system bind (docs/10 §7): notify_bind link -> browser OAuth."""
    await env.hub.notify_bind(uid, system)
    await env.settle()
    link = re.search(r"ticket=([\w-]+)", env.conn.texts(uid)[-1]).group(1)
    async with await _browser(env) as browser:
        r = await browser.get("/oauth/bind", params={"ticket": link})
        assert r.status_code == 302, r.text
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert q["state"][0] == link  # the ticket is the oauth state; system travels with it
        _, code = await authorize_code(env.mock_app, env.mock_settings, external_uid,
                                       state=q["state"][0], system=system)
        return await browser.get("/oauth/callback", params={"code": code, "state": q["state"][0]})


async def _count(conn, table):
    return (await db.fetchone(conn, f"SELECT COUNT(*) c FROM {table}"))["c"]


async def test_notify_bind_sends_notice_meta(env):
    """Rate limiting lives in gateway-back now (docs/13 §5.5): the panel sends
    the notice with meta instead of rate-limiting locally."""
    await env.bind("zhangsan")
    a = env.users["zhangsan"]
    await env.hub.notify_bind(a, "hr")
    await env.settle()
    payload = env.conn.to(a)[-1]["payload"]
    assert payload["notice"] == {"kind": "bind_required_hr", "force": False}


# --- additional-system bind (docs/10 §5.1, _attach_bind) ----------------------

async def test_attach_second_system_maps_and_stores_token(env):
    """zhangsan(oa) + hr_zhangsan(hr): one agent_user, two mappings, two vault
    rows. No back binding call: the agent_user already exists (docs/13 §6)."""
    await env.bind("zhangsan")
    a = env.users["zhangsan"]
    r = await _attach_via_link(env, a, "hr_zhangsan")
    assert r.status_code == 200, r.text
    assert await env.hub.identity.by_external_uid("hr", "hr_zhangsan") == a
    rows = await db.fetchall(env.hub.conn, "SELECT system FROM identity_map_b WHERE agent_user_id=?", (a,))
    assert {row["system"] for row in rows} == {"oa", "hr"}
    assert await _count(env.hub.conn, "identity_map_b") == 2
    assert await env.hub.vault.status(a, "oa") == "active"
    assert await env.hub.vault.status(a, "hr") == "active"
    assert len(env.conn.ensure_calls) == 1 and env.conn.confirm_calls == []  # only the initial bind


async def test_first_bind_by_emp_no_reuses_backs_agent_user(env):
    """hr binds first (back creates by emp_no); the oa bind for the same emp_no
    gets the same agent_user_id back and only attaches its mapping row."""
    await env.bind("hr_zhangsan", system="hr")
    a = env.users["hr_zhangsan"]
    r = await env.bind("zhangsan", state="bs_oa_late", system="oa")
    assert r.status_code == 200, r.text
    assert env.users["zhangsan"] == a
    assert await _count(env.hub.conn, "identity_map_b") == 2
    assert env.conn.ensure_calls[-1]["state"] == "bs_oa_late"
    assert env.conn.ensure_calls[-1]["emp_no"]  # back merges on emp_no, panel just passes it


async def test_attach_rejects_disabled_agent_user(env):
    """back is the authority on agent_user status: a disabled user cannot attach
    another system (docs/13 §5.5 identity/status gate)."""
    await env.bind("zhangsan")
    a = env.users["zhangsan"]
    env.conn.identity_statuses[a] = "disabled"
    r = await _attach_via_link(env, a, "hr_zhangsan")
    assert r.status_code == 400
    assert "账号不可用" in r.text
    assert await env.hub.identity.by_external_uid("hr", "hr_zhangsan") is None
    assert await env.hub.vault.status(a, "hr") is None


async def test_attach_rejects_account_already_mapped_to_another_user(env):
    await env.bind("zhangsan")
    await env.bind("wangwu", state="bs_w")
    b = env.users["wangwu"]
    # simulate (hr, hr_zhangsan) already belonging to another agent_user
    await db.run(env.hub.conn,
                 "INSERT INTO identity_map_b(agent_user_id,system,external_uid,created_at) "
                 "VALUES(?,'hr','hr_zhangsan',?)", (b, time.time()))
    r = await _attach_via_link(env, env.users["zhangsan"], "hr_zhangsan")
    assert r.status_code == 400
    assert "已绑定到其他用户" in r.text
    assert await _count(env.hub.conn, "identity_map_b") == 3  # no new mapping


# --- per-system webhooks (docs/10 §8.3) -------------------------------------

async def test_system_webhook_unknown_system_404(env):
    r = await env.webhook("zz", "user.disabled", {"uid": "zhangsan"}, key="anything")
    assert r.status_code == 404


async def test_system_webhook_rejects_other_systems_key(env):
    r = await env.webhook("hr", "user.disabled", {"uid": "hr_zhangsan"},
                          key=SYSTEM_WEBHOOK_SECRETS["oa"])
    assert r.status_code == 401


async def test_system_webhook_registry_is_per_system(env):
    # hr has no event source in v1: its registry is empty -> unknown_event_type
    r = await env.webhook("hr", "user.disabled", {"uid": "hr_zhangsan"})
    assert r.status_code == 422


async def test_system_event_uid_lookup_is_scoped_by_system(env):
    """The same uid string mapped in two systems must not cross people: an oa
    event resolves (oa, uid) only — b's hr mapping is untouched."""
    await env.bind("zhangsan")
    a = env.users["zhangsan"]
    await env.bind("wangwu", state="bs_w")
    b = env.users["wangwu"]
    await db.run(env.hub.conn,
                 "INSERT INTO identity_map_b(agent_user_id,system,external_uid,created_at) "
                 "VALUES(?,'hr','zhangsan',?)", (b, time.time()))
    r = await env.webhook("oa", "user.disabled", {"uid": "zhangsan"})
    assert r.status_code == 202
    await env.settle()
    assert await env.hub.vault.status(a, "oa") == "revoked"   # only a is disabled ...
    assert await env.hub.vault.status(b, "oa") == "active"    # ... b keeps its oa token
    assert env.conn.lifecycle_calls == [{"agent_user_id": a, "status": "disabled",
                                         "reason": "user_disabled"}]


# --- default bind system (docs/10 §3, §6.1) ---------------------------------

async def test_bind_without_system_uses_default(env):
    r = await env.client.get("/oauth/bind", params={"state": "bs_def"})
    assert r.status_code == 302
    assert "/oa/oauth/authorize" in r.headers["location"]  # fixture default is "oa"


async def test_bind_explicit_system_wins_over_default(env):
    r = await env.client.get("/oauth/bind", params={"state": "bs_exp", "system": "hr"})
    assert r.status_code == 302
    assert "/hr/oauth/authorize" in r.headers["location"]