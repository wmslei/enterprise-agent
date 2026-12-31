"""Tenant ACL enforcement (docs/14 T4) + cross-tenant isolation (T5).

Covers: acl_allows entry lookup (exact name > "*" entry > fail-closed, user:
rules, role: fail-closed without a role source), tools/list and /jobs/kinds
filtering, the second check at call/submit time, and the requirement that a
denied surface is indistinguishable from an unknown one (docs/14 §5: no
cross-tenant oracle, no "it exists but you can't see it" leak).
"""

import pytest

from control_plane import db
from control_plane.jobs.registry import JOB_KINDS
from control_plane.tenants import acl_allows

pytestmark = pytest.mark.anyio


async def mcp(env, method, params=None, tenant="default", session_id="sess_zs"):
    headers = {"Authorization": f"Bearer {env.hub.s.k_agent_mcp}", "Content-Type": "application/json",
               "X-Session-Id": session_id, "X-Run-Id": "run_1", "X-Tenant-Id": tenant}
    if session_id in env.sessions:
        headers["X-Agent-User-Id"] = env.sessions[session_id]
    return await env.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                 headers=headers)


async def jobs_kinds(env, session_id, tenant="default"):
    h = {"Authorization": f"Bearer {env.hub.s.k_agent_jobs}",
         "X-Session-Id": session_id, "X-Run-Id": "run_1", "X-Tenant-Id": tenant}
    if session_id in env.sessions:
        h["X-Agent-User-Id"] = env.sessions[session_id]
    return await env.client.get("/jobs/kinds", headers=h)


async def jobs_submit(env, session_id, kind, args=None, tenant="default"):
    h = {"Authorization": f"Bearer {env.hub.s.k_agent_jobs}",
         "X-Session-Id": session_id, "X-Run-Id": "run_1", "X-Tenant-Id": tenant}
    if session_id in env.sessions:
        h["X-Agent-User-Id"] = env.sessions[session_id]
    return await env.client.post("/jobs/submit", headers=h,
                                 json={"kind": kind, "args": args or {}})


async def jobs_status(env, session_id, kind, out_job_id, tenant="default"):
    h = {"Authorization": f"Bearer {env.hub.s.k_agent_jobs}",
         "X-Session-Id": session_id, "X-Run-Id": "run_1", "X-Tenant-Id": tenant}
    if session_id in env.sessions:
        h["X-Agent-User-Id"] = env.sessions[session_id]
    return await env.client.get(f"/jobs/status?kind={kind}&out_job_id={out_job_id}", headers=h)


async def bound(env, uid, system="oa"):
    state = f"bs_{uid}_{system}"
    r = await env.bind(uid, state=state, system=system)
    assert r.status_code == 200, r.text
    session_id = f"sess_{uid}"
    env.sessions[session_id] = env.users[uid]
    return session_id


def _media_kind():
    media = next(k for k in JOB_KINDS if k.kind == "media")
    return {"kind": media.kind, "system": media.system, "description": media.description,
            "submit_path": media.submit_path, "status_path": media.status_path,
            "args_schema": media.args_schema()}


_GET_DOC = {"name": "get_doc", "description": "查文档", "risk": "read", "system": "oa",
            "endpoint": {"method": "GET", "path": "/api/docs/{doc_id}"},
            "args_schema": {"type": "object", "properties": {"doc_id": {"type": "string"}},
                            "required": ["doc_id"]}}
_SEARCH = {"name": "search_employees", "description": "搜人", "risk": "read", "system": "hr",
           "handler": "search_employees",
           "args_schema": {"type": "object",
                           "properties": {"query": {"type": "string", "minLength": 1},
                                          "top_k": {"type": "integer", "minimum": 1, "maximum": 20}},
                           "required": ["query"]}}


# ---------------------------------------------------------------- unit: entry lookup


def test_acl_entry_lookup():
    acl = {"tools": {"get_doc": ["*"], "*": ["user:u1"]}, "job_kinds": {}}
    assert acl_allows(acl, "tools", "get_doc", "u2")        # exact entry wins over "*"
    assert acl_allows(acl, "tools", "other", "u1")          # "*" entry, user rule
    assert not acl_allows(acl, "tools", "other", "u2")
    assert not acl_allows(acl, "job_kinds", "media", "u1")  # no entry at all -> deny
    assert not acl_allows({}, "tools", "x", "u1")           # empty config -> deny


def test_acl_role_rules_fail_closed():
    # v1 carries no identity source for roles: a role rule never matches
    acl = {"tools": {"search_employees": ["role:manager"]}, "job_kinds": {}}
    assert not acl_allows(acl, "tools", "search_employees", "u1")


# ---------------------------------------------------------------- tools surface


async def _acl_tenant(env, zhangsan_id, with_media=False):
    await env.hub.tenants.upsert("acl_t", {
        "tenant_id": "acl_t",
        "tools": [_SEARCH, _GET_DOC],
        "job_kinds": [_media_kind()] if with_media else [],
        "acl": {"tools": {"get_doc": ["*"], "search_employees": [f"user:{zhangsan_id}"]},
                "job_kinds": {"media": [f"user:{zhangsan_id}"]} if with_media else {}},
    })


async def test_acl_filters_tools_list_per_user(env):
    zs = await bound(env, "zhangsan")
    ls = await bound(env, "lisi")
    await _acl_tenant(env, env.users["zhangsan"])

    r = await mcp(env, method="tools/list", tenant="acl_t", session_id=zs)
    assert {t["name"] for t in r.json()["result"]["tools"]} == {"search_employees", "get_doc"}
    r = await mcp(env, method="tools/list", tenant="acl_t", session_id=ls)
    assert {t["name"] for t in r.json()["result"]["tools"]} == {"get_doc"}


async def test_acl_denied_call_is_indistinguishable_from_unknown(env):
    ls = await bound(env, "lisi")
    await bound(env, "zhangsan")
    await _acl_tenant(env, env.users["zhangsan"])

    denied = await mcp(env, method="tools/call", tenant="acl_t", session_id=ls,
                       params={"name": "search_employees", "arguments": {"query": "x", "top_k": 3}})
    typo = await mcp(env, method="tools/call", tenant="acl_t", session_id=ls,
                     params={"name": "search_employees_typo", "arguments": {}})
    assert denied.status_code == typo.status_code == 200
    for r in (denied, typo):
        assert r.json()["result"]["isError"] is True
        assert "未知工具：" in r.json()["result"]["content"][0]["text"]
    # internally distinguishable for audit
    rows = await db.fetchall(
        env.hub.conn,
        "SELECT json_extract(detail_json, '$.status') s FROM audit_log WHERE action='tool.call'")
    statuses = {r["s"] for r in rows}
    assert "acl_denied" in statuses and "unknown_tool" in statuses


async def test_acl_allowed_user_reaches_next_gate(env):
    # zhangsan owns the search_employees rule but is only bound to oa: passes
    # the ACL and hits the vault gate (authorization_required), not "unknown".
    zs = await bound(env, "zhangsan", system="oa")
    await _acl_tenant(env, env.users["zhangsan"])
    r = await mcp(env, method="tools/call", tenant="acl_t", session_id=zs,
                  params={"name": "search_employees", "arguments": {"query": "x", "top_k": 3}})
    assert r.json()["error"]["code"] == -32002


# ---------------------------------------------------------------- jobs surface


async def test_acl_filters_kinds_and_blocks_submit_and_status(env):
    zs = await bound(env, "zhangsan")
    ls = await bound(env, "lisi")
    await _acl_tenant(env, env.users["zhangsan"], with_media=True)

    r = await jobs_kinds(env, zs, tenant="acl_t")
    assert [k["kind"] for k in r.json()["kinds"]] == ["media"]
    r = await jobs_kinds(env, ls, tenant="acl_t")
    assert r.json()["kinds"] == []

    for r in (await jobs_submit(env, ls, "media", tenant="acl_t"),
              await jobs_status(env, ls, "media", "oj_x", tenant="acl_t")):
        assert r.status_code == 400
        assert r.json()["message"] == "unknown job kind: 'media'"


# ---------------------------------------------------------------- tenant attribution


async def test_ticket_vault_and_mapping_carry_tenant(env):
    t = await env.hub.identity.create_ticket("bind", "oa", agent_user_id="u_x", tenant_id="acme")
    assert (await env.hub.identity.get_ticket(t))["tenant_id"] == "acme"
    t2 = await env.hub.identity.create_ticket("reauth", "oa", agent_user_id="u_x")
    assert (await env.hub.identity.get_ticket(t2))["tenant_id"] == "default"

    await env.hub.vault.store("u_x", "oa", {"access_token": "a", "refresh_token": "r",
                                            "expires_in": 900, "scope": "x"}, tenant_id="acme")
    row = await db.fetchone(env.hub.conn,
                            "SELECT tenant_id FROM vault_tokens WHERE agent_user_id='u_x' AND system='oa'")
    assert row["tenant_id"] == "acme"

    await env.hub.identity.attach("oa", "u_x", "ext_x", tenant_id="acme")
    row = await db.fetchone(env.hub.conn,
                            "SELECT tenant_id FROM identity_map_b WHERE agent_user_id='u_x'")
    assert row["tenant_id"] == "acme"


# ---------------------------------------------------------------- cross-tenant isolation


async def test_two_custom_tenants_are_mutually_invisible(env):
    s_a = await bound(env, "zhangsan")
    s_b = await bound(env, "lisi")
    await env.hub.tenants.upsert("t_alpha", {
        "tenant_id": "t_alpha", "tools": [_GET_DOC], "job_kinds": [],
        "acl": {"tools": {"*": ["*"]}, "job_kinds": {}}})
    await env.hub.tenants.upsert("t_beta", {
        "tenant_id": "t_beta", "tools": [_SEARCH], "job_kinds": [],
        "acl": {"tools": {"*": ["*"]}, "job_kinds": {}}})

    r = await mcp(env, method="tools/list", tenant="t_alpha", session_id=s_a)
    assert {t["name"] for t in r.json()["result"]["tools"]} == {"get_doc"}
    r = await mcp(env, method="tools/list", tenant="t_beta", session_id=s_b)
    assert {t["name"] for t in r.json()["result"]["tools"]} == {"search_employees"}

    # A calling B's tool (and vice versa): same "unknown" response, no oracle.
    r = await mcp(env, method="tools/call", tenant="t_alpha", session_id=s_a,
                  params={"name": "search_employees", "arguments": {"query": "x", "top_k": 3}})
    typo = await mcp(env, method="tools/call", tenant="t_alpha", session_id=s_a,
                     params={"name": "search_employees_typo", "arguments": {}})
    assert "未知工具：" in r.json()["result"]["content"][0]["text"]
    assert "未知工具：" in typo.json()["result"]["content"][0]["text"]