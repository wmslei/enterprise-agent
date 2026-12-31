"""Tenant-config tests (docs/14 T2).

Covers: args-model rebuild round-trip, the 'default' tenant seed created by
Hub.create, tenant-scoped tool/kind surfaces over the real routers, unknown
tenant and invalid config collapsing to an empty surface (docs/14 §5),
subset tenants, endpoint-template rendering, and ACL parsing.
"""

import json
from types import SimpleNamespace

import pytest

from control_plane import db
from control_plane.jobs.registry import JOB_KINDS
from control_plane.mcp_server.tools import PLUGINS, build_tools
from control_plane.tenants import (DEFAULT_TENANT_ID, TenantConfigError, ToolDef,
                                   build_args_model, call_endpoint, default_tenant_config,
                                   parse_tenant_config, resolve_tenant, seed_default_tenant)

pytestmark = pytest.mark.anyio

BUILTIN_TOOL_NAMES = {t.name for t in build_tools()}


async def mcp(env, *, method, params=None, tenant=..., session_id="sess_x", run_id="run_1"):
    headers = {"Authorization": f"Bearer {env.hub.s.k_agent_mcp}", "Content-Type": "application/json",
               "X-Session-Id": session_id, "X-Run-Id": run_id}
    if session_id in env.sessions:
        headers["X-Agent-User-Id"] = env.sessions[session_id]
    if tenant is not ...:
        headers["X-Tenant-Id"] = tenant
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return await env.client.post("/mcp", json=body, headers=headers)


async def jobs_kinds(env, session_id, tenant=...):
    h = {"Authorization": f"Bearer {env.hub.s.k_agent_jobs}",
         "X-Session-Id": session_id, "X-Run-Id": "run_1"}
    if session_id in env.sessions:
        h["X-Agent-User-Id"] = env.sessions[session_id]
    if tenant is not ...:
        h["X-Tenant-Id"] = tenant
    return await env.client.get("/jobs/kinds", headers=h)


async def bound(env, uid, system="oa"):
    await env.bind(uid, system=system)
    session_id = f"sess_{uid}"
    env.sessions[session_id] = env.users[uid]
    return session_id


# --- args-model rebuild -------------------------------------------------------------

def test_builtin_schemas_rebuild_with_same_surface():
    """Every built-in schema (11 tools + the video/image kinds) must rebuild a
    model whose field surface matches — the seed path depends on this."""
    schemas = [(f"tool:{t.name}", t.args.model_json_schema()) for t in build_tools()]
    schemas += [(f"kind:{k.kind}", k.args_schema()) for k in JOB_KINDS]
    assert len(schemas) == 13
    for label, schema in schemas:
        clean = {k: v for k, v in schema.items() if k != "title"}
        model = build_args_model(f"T{label.replace(':', '_').replace('-', '_')}", clean)
        rebuilt = model.model_json_schema()
        assert set(rebuilt["properties"]) == set(clean.get("properties", {})), label
        assert set(rebuilt.get("required", [])) == set(clean.get("required", [])), label


def test_rebuilt_model_enforces_constraints_and_extra_policy():
    schema = {"type": "object",
              "properties": {"query": {"type": "string", "minLength": 2},
                             "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                             "mode": {"type": "string", "enum": ["fast", "full"]}},
              "required": ["query"]}
    model = build_args_model("T", schema)
    assert model.model_validate({"query": "ab"}).model_dump() == {"query": "ab", "top_k": 5, "mode": None}
    with pytest.raises(Exception):
        model.model_validate({"query": "a"})            # minLength
    with pytest.raises(Exception):
        model.model_validate({"top_k": 5})              # required
    with pytest.raises(Exception):
        model.model_validate({"query": "ab", "top_k": 11})  # maximum
    with pytest.raises(Exception):
        model.model_validate({"query": "ab", "mode": "turbo"})  # enum

    allow = build_args_model("T2", schema, extra="allow")
    assert allow.model_validate({"query": "ab", "simulate_seconds": 3}).simulate_seconds == 3
    forbid = build_args_model("T3", schema, extra="forbid")
    with pytest.raises(Exception):
        forbid.model_validate({"query": "ab", "simulate_seconds": 3})


def test_rebuilt_model_handles_optional_and_anyof_null():
    schema = {"type": "object",
              "properties": {"status": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
              "required": []}
    model = build_args_model("T", schema)
    assert model.model_validate({}).status is None
    assert model.model_validate({"status": None}).status is None
    assert model.model_validate({"status": "pending"}).status == "pending"


# --- seed shape -----------------------------------------------------------------------

async def test_default_tenant_seeded_at_create(env):
    row = await db.fetchone(env.hub.conn, "SELECT config_json FROM tenants WHERE tenant_id=?",
                            DEFAULT_TENANT_ID)
    assert row is not None
    cfg = parse_tenant_config(json.loads(row["config_json"]), known_systems={"oa", "hr"})
    assert {t.name for t in cfg.tools} == BUILTIN_TOOL_NAMES
    assert [k.kind for k in cfg.job_kinds] == ["video", "image"]
    for t in cfg.tools:
        assert (t.handler is None) != (t.endpoint is None)
        if t.handler is not None:
            assert t.handler in PLUGINS
    assert cfg.acl["tools"]["*"] == ["*"]


async def test_seed_is_idempotent(env):
    assert await seed_default_tenant(env.hub.tenants) is False
    n = (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM tenants"))["c"]
    assert n == 1


async def test_seed_tolerates_invalid_default_row(env):
    """A broken default row must not brick startup (docs/14 §5): the panel comes
    up and the default tenant degrades to an empty surface until the row — or
    the env that broke it — is fixed. Covers both corruption modes: valid JSON
    with an invalid config, and malformed JSON."""
    async with db.tx(env.hub.conn):
        await db.run(env.hub.conn, "UPDATE tenants SET config_json='{}' WHERE tenant_id=?",
                     (DEFAULT_TENANT_ID,))
    assert await seed_default_tenant(env.hub.tenants) is False  # no raise
    assert await resolve_tenant(env.hub, DEFAULT_TENANT_ID) is None
    async with db.tx(env.hub.conn):
        await db.run(env.hub.conn, "UPDATE tenants SET config_json='{not json' WHERE tenant_id=?",
                     (DEFAULT_TENANT_ID,))
    assert await seed_default_tenant(env.hub.tenants) is False  # no raise
    assert await resolve_tenant(env.hub, DEFAULT_TENANT_ID) is None


async def test_seed_rejects_config_for_unknown_system(env):
    bad = default_tenant_config()
    bad["tools"][0]["system"] = "ghost-system"
    with pytest.raises(TenantConfigError):
        await env.hub.tenants.upsert(DEFAULT_TENANT_ID, bad)


# --- router surfaces ------------------------------------------------------------------

async def test_tools_list_default_tenant_shape(env):
    session_id = await bound(env, "zhangsan")
    r = await mcp(env, method="tools/list", session_id=session_id)
    tools = r.json()["result"]["tools"]
    assert {t["name"] for t in tools} == BUILTIN_TOOL_NAMES
    for t in tools:
        assert t["system"] in ("oa", "hr")
        assert "title" not in t["inputSchema"]


async def test_unknown_tenant_sees_empty_surface(env):
    session_id = await bound(env, "zhangsan")
    r = await mcp(env, method="tools/list", tenant="ghost_tenant", session_id=session_id)
    assert r.json()["result"]["tools"] == []
    r = await mcp(env, method="tools/call", tenant="ghost_tenant", session_id=session_id,
                  params={"name": "search_docs", "arguments": {"query": "x", "top_k": 3}})
    body = r.json()
    assert body["result"]["isError"] is True
    assert "未知工具" in body["result"]["content"][0]["text"]
    # same error shape as a tool name that exists nowhere (docs/14 §5: an
    # unknown tenant never looks different from an unknown tool)
    r2 = await mcp(env, method="tools/call", session_id=session_id,
                   params={"name": "search_docs_typo", "arguments": {}})
    body2 = r2.json()
    assert body2["result"]["isError"] is True
    assert "未知工具" in body2["result"]["content"][0]["text"]
    r = await jobs_kinds(env, session_id, tenant="ghost_tenant")
    assert r.json()["kinds"] == []


async def test_subset_tenant_surface_and_call(env):
    await env.hub.tenants.upsert("team_a", {
        "tenant_id": "team_a",
        "tools": [{"name": "get_doc", "description": "查文档", "risk": "read", "system": "oa",
                   "endpoint": {"method": "GET", "path": "/api/docs/{doc_id}"},
                   "args_schema": {"type": "object",
                                   "properties": {"doc_id": {"type": "string"}},
                                   "required": ["doc_id"]}}],
        "job_kinds": [],
        "acl": {"tools": {"*": ["*"]}, "job_kinds": {}},
    })
    session_id = await bound(env, "lisi")
    r = await mcp(env, method="tools/list", tenant="team_a", session_id=session_id)
    tools = r.json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["get_doc"]
    assert tools[0]["system"] == "oa"

    # the subset tenant cannot see or call the default tenant's surface
    r = await mcp(env, method="tools/call", tenant="team_a", session_id=session_id,
                  params={"name": "search_employees", "arguments": {"query": "x", "top_k": 3}})
    assert "未知工具" in r.json()["result"]["content"][0]["text"]
    r = await jobs_kinds(env, session_id, tenant="team_a")
    assert r.json()["kinds"] == []

    # the declared endpoint tool actually executes against the owning system
    r = await mcp(env, method="tools/call", tenant="team_a", session_id=session_id,
                  params={"name": "get_doc", "arguments": {"doc_id": "doc_handbook"}})
    body = r.json()
    assert "error" not in body, body
    assert body["result"]["isError"] is False
    assert "员工手册" in body["result"]["content"][0]["text"]


async def test_invalid_config_is_empty_surface_not_crash(env):
    # bypass upsert validation to simulate a hand-edited/corrupted row
    await db.run(env.hub.conn,
                 "INSERT INTO tenants(tenant_id, config_json, created_at, updated_at) VALUES(?,?,?,?)",
                 "broken_t", '{"tenant_id": "broken_t", "tools": [{"name": "x", "description": "d",'
                 ' "risk": "read", "system": "ghost", "handler": "nope"}], "job_kinds": [], "acl": {}}',
                 0.0, 0.0)
    session_id = await bound(env, "zhangsan")
    r = await mcp(env, method="tools/list", tenant="broken_t", session_id=session_id)
    assert r.status_code == 200
    assert r.json()["result"]["tools"] == []
    n = (await db.fetchone(env.hub.conn,
                           "SELECT COUNT(*) c FROM audit_log WHERE action='tenant.config_invalid'"))["c"]
    assert n >= 1


# --- endpoint engine -----------------------------------------------------------------

class _StubHandler:
    def __init__(self):
        self.calls = []

    async def request(self, method, path, params=None, json=None):
        self.calls.append((method, path, params, json))
        return {"ok": True}


def _endpoint_tdef():
    schema = {"type": "object",
              "properties": {"query": {"type": "string"}, "top_k": {"type": "integer"},
                             "status": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
              "required": ["query"]}
    return ToolDef(name="search_docs", description="d", args_schema=schema, risk="read",
                   system="oa", handler=None,
                   endpoint={"method": "POST", "path": "/api/docs/search",
                             "query": {"status": "{status}"},
                             "body": {"query": "{query}", "top_k": "{top_k}"}},
                   args_model=build_args_model("T", schema))


async def test_call_endpoint_renders_and_drops_none():
    stub = _StubHandler()
    hub = SimpleNamespace(systems=SimpleNamespace(for_user=lambda uid, system: stub))
    user = SimpleNamespace(agent_user_id="u1")
    model = _endpoint_tdef().args_model

    await call_endpoint(hub, user, _endpoint_tdef(), model.model_validate({"query": "q", "top_k": 3}))
    assert stub.calls == [("POST", "/api/docs/search", None, {"query": "q", "top_k": 3})]

    await call_endpoint(hub, user, _endpoint_tdef(),
                        model.model_validate({"query": "q", "status": "pending"}))
    # None values drop out of both query and body (omit-None semantics)
    assert stub.calls[-1] == ("POST", "/api/docs/search", {"status": "pending"}, {"query": "q"})


# --- ACL parsing -----------------------------------------------------------------------

def test_acl_rules_parsed_and_validated():
    cfg = parse_tenant_config({"tenant_id": "t1", "acl": {
        "tools": {"search_docs": ["*", "user:u_1", "role:approver"], "get_doc": ["user:u_2"]},
        "job_kinds": {"video": ["*"]}}})
    assert cfg.acl["tools"]["search_docs"] == ["*", "user:u_1", "role:approver"]
    for bad in ({"tools": {"x": ["everyone"]}},        # unknown rule shape
                {"tools": {"x": []}},                   # empty rule list
                {"tools": {"x": "user:u"}},             # not a list
                {"job_kinds": {"video": ["user:UPPER"]}}):  # rule charset
        with pytest.raises(TenantConfigError):
            parse_tenant_config({"tenant_id": "t1", "acl": bad})


def test_parse_rejects_bad_shapes():
    with pytest.raises(TenantConfigError):
        parse_tenant_config({"tools": []})  # missing tenant_id
    with pytest.raises(TenantConfigError):
        parse_tenant_config({"tenant_id": "T1!"})  # bad tenant_id charset
    with pytest.raises(TenantConfigError):
        parse_tenant_config({"tenant_id": "t1", "tools": [
            {"name": "dup", "description": "d", "risk": "read", "system": "oa", "handler": "get_doc"},
            {"name": "dup", "description": "d", "risk": "read", "system": "oa", "handler": "get_doc"}]})
    with pytest.raises(TenantConfigError):  # both handler and endpoint
        parse_tenant_config({"tenant_id": "t1", "tools": [
            {"name": "x", "description": "d", "risk": "read", "system": "oa",
             "handler": "get_doc", "endpoint": {"method": "GET", "path": "/x"}}]})
    with pytest.raises(TenantConfigError):  # neither
        parse_tenant_config({"tenant_id": "t1", "tools": [
            {"name": "x", "description": "d", "risk": "read", "system": "oa"}]})


# --- resolve_tenant --------------------------------------------------------------------

async def test_resolve_tenant_unknown_is_none(env):
    assert await resolve_tenant(env.hub, "no_such_tenant") is None
    cfg = await resolve_tenant(env.hub, DEFAULT_TENANT_ID)
    assert cfg is not None and cfg.tenant_id == DEFAULT_TENANT_ID