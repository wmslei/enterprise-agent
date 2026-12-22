"""Multi-system identity tests (docs/10 §5, §7, §8.3): cross-system merge by
emp_no, the four emp_no verification branches, account conflict, emp_no unique
index behaviour, per-system webhooks and (system, uid) reverse lookup."""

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


# --- cross-system merge (docs/10 §5.1) --------------------------------------

async def test_attach_merges_second_system_by_emp_no(env):
    """zhangsan(oa) + hr_zhangsan(hr): different uids, same emp_no -> one agent_user,
    two mappings, two vault rows."""
    await env.bind("zhangsan")
    a = env.users["zhangsan"]
    r = await _attach_via_link(env, a, "hr_zhangsan")
    assert r.status_code == 200, r.text
    assert await env.hub.identity.by_external_uid("hr", "hr_zhangsan") == a
    rows = await db.fetchall(env.hub.conn, "SELECT system FROM identity_map_b WHERE agent_user_id=?", (a,))
    assert {row["system"] for row in rows} == {"oa", "hr"}
    assert await _count(env.hub.conn, "agent_users") == 1
    assert await env.hub.vault.status(a, "oa") == "active"
    assert await env.hub.vault.status(a, "hr") == "active"


async def test_first_bind_by_emp_no_attaches_instead_of_creating(env):
    """Reverse order: hr first bind creates the agent_user; the oa first bind for the
    same emp_no attaches (merge on first bind, docs/10 §5.1/§10)."""
    await env.bind("hr_zhangsan", system="hr")
    a = env.users["hr_zhangsan"]
    r = await env.bind("zhangsan", state="bs_oa_late", system="oa")
    assert r.status_code == 200, r.text
    assert env.users["zhangsan"] == a
    assert await _count(env.hub.conn, "agent_users") == 1
    assert env.conn.confirm_calls[-1]["state"] == "bs_oa_late"
    audit = await db.fetchone(env.hub.conn,
                              "SELECT * FROM audit_log WHERE action='agent_user.merged'")
    assert audit is not None


async def test_ensure_emp_no_race_relooks_up_and_attaches(env, monkeypatch):
    """Concurrent first bind colliding on the emp_no unique index: the IntegrityError
    path re-looks-up and attaches instead of creating a duplicate (docs/10 §5.1)."""
    await env.bind("hr_zhangsan", system="hr")
    a = env.users["hr_zhangsan"]
    original = env.hub.identity.by_emp_no
    calls = {"n": 0}

    async def stale_read(emp_no):
        calls["n"] += 1
        if calls["n"] == 1:  # simulate the race: first lookup misses the holder
            return None
        return await original(emp_no)

    monkeypatch.setattr(env.hub.identity, "by_emp_no", stale_read)
    r = await env.bind("zhangsan", state="bs_race", system="oa")
    assert r.status_code == 200, r.text
    assert env.users["zhangsan"] == a
    assert await _count(env.hub.conn, "agent_users") == 1
    assert await env.hub.vault.status(a, "oa") == "active"


# --- emp_no verification branches (docs/10 §5.1, _attach_bind step 1) -------

async def test_attach_adopts_empty_emp_no(env):
    await env.bind("zhangsan")
    a = env.users["zhangsan"]
    await db.run(env.hub.conn, "UPDATE agent_users SET emp_no=NULL WHERE agent_user_id=?", (a,))
    r = await _attach_via_link(env, a, "hr_zhangsan")
    assert r.status_code == 200, r.text
    assert (await env.hub.identity.get(a))["emp_no"] == "E003"


async def test_attach_rejects_emp_no_mismatch(env):
    await env.bind("zhangsan")  # E003
    a = env.users["zhangsan"]
    r = await _attach_via_link(env, a, "hr_wangwu")  # E004: another person's account
    assert r.status_code == 400
    assert "工号不匹配" in r.text
    assert await env.hub.identity.by_external_uid("hr", "hr_wangwu") is None
    assert await env.hub.vault.status(a, "hr") is None
    # the token obtained during the flow was revoked at the internal system
    n = (await db.fetchone(env.mi, "SELECT COUNT(*) c FROM tokens WHERE revoked_at IS NOT NULL"))["c"]
    assert n >= 1


async def test_failed_bind_clears_notice_throttle(env):
    """A rejected bind must not lock the user out of fresh links for notice_interval:
    the failure clears the throttle, the next notify_bind re-sends immediately."""
    await env.bind("zhangsan")  # E003
    a = env.users["zhangsan"]
    r = await _attach_via_link(env, a, "hr_wangwu")  # E004 -> identity_conflict
    assert r.status_code == 400
    n_before = len(env.conn.texts(a))
    await env.hub.notify_bind(a, "hr")
    await env.settle()
    assert len(env.conn.texts(a)) == n_before + 1  # fresh link, not throttled
    n2 = len(env.conn.texts(a))
    await env.hub.notify_bind(a, "hr")
    await env.settle()
    assert len(env.conn.texts(a)) == n2  # throttle active again for repeats


async def test_attach_trusts_when_system_returns_no_emp_no(env):
    await env.bind("zhangsan")
    a = env.users["zhangsan"]
    await env.mi_exec("UPDATE users SET emp_no='' WHERE uid='hr_zhangsan'")
    r = await _attach_via_link(env, a, "hr_zhangsan")
    assert r.status_code == 200, r.text
    assert (await env.hub.identity.get(a))["emp_no"] == "E003"  # untouched


async def test_attach_does_not_steal_held_emp_no(env):
    """Adopt branch: emp_no already held by another agent_user -> not adopted, stays empty."""
    await env.bind("zhangsan")
    a = env.users["zhangsan"]
    await env.bind("wangwu", state="bs_w")
    b = env.users["wangwu"]
    await db.run(env.hub.conn, "UPDATE agent_users SET emp_no=NULL WHERE agent_user_id=?", (a,))
    await db.run(env.hub.conn, "UPDATE agent_users SET emp_no='E003' WHERE agent_user_id=?", (b,))
    r = await _attach_via_link(env, a, "hr_zhangsan")
    assert r.status_code == 200, r.text  # bind proceeds; only the adopt is refused
    assert not (await env.hub.identity.get(a))["emp_no"]
    assert await env.hub.identity.by_external_uid("hr", "hr_zhangsan") == a


# --- account conflict (docs/10 §5.1, _attach_bind step 2) -------------------

async def test_attach_rejects_account_already_mapped_to_another_user(env):
    await env.bind("zhangsan")
    a = env.users["zhangsan"]
    await env.bind("wangwu", state="bs_w")
    b = env.users["wangwu"]
    # simulate (hr, hr_zhangsan) already belonging to another agent_user
    await db.run(env.hub.conn,
                 "INSERT INTO identity_map_b(agent_user_id,system,external_uid,created_at) "
                 "VALUES(?,'hr','hr_zhangsan',?)", (b, time.time()))
    r = await _attach_via_link(env, a, "hr_zhangsan")
    assert r.status_code == 400
    assert "已绑定到其他用户" in r.text
    assert await _count(env.hub.conn, "identity_map_b") == 3  # no new mapping for a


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
    """The same uid string mapped in two systems must not cross people: an oa event
    resolves (oa, uid) only."""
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
    status = {row["agent_user_id"]: row["status"] for row in
              await db.fetchall(env.hub.conn, "SELECT agent_user_id, status FROM agent_users")}
    assert status[a] == "disabled"
    assert status[b] == "active"


# --- default bind system (docs/10 §3, §6.1) ---------------------------------

async def test_bind_without_system_uses_default(env):
    r = await env.client.get("/oauth/bind", params={"state": "bs_def"})
    assert r.status_code == 302
    assert "/oa/oauth/authorize" in r.headers["location"]  # fixture default is "oa"


async def test_bind_explicit_system_wins_over_default(env):
    r = await env.client.get("/oauth/bind", params={"state": "bs_exp", "system": "hr"})
    assert r.status_code == 302
    assert "/hr/oauth/authorize" in r.headers["location"]