"""Control-plane MCP server tests (docs/08 §5).

Covers: per-request auth, header pairing, initialize handshake, live
authorization on every call (-32001), tool listing, permission-filtered
search/get, propose-card flow (never executes, non-approver blocked),
unknown tools, invalid args, and run-scoped resolution caching.
"""

import json

import pytest

from control_plane import db
from control_plane.mcp_server.router import AUTH_LOST_CODE, AUTH_REQUIRED_CODE

pytestmark = pytest.mark.anyio

TOOL_NAMES = {
    "search_docs", "get_doc", "list_pending_approvals", "get_approval",
    "propose_approval_decision", "submit_approval", "list_my_approvals",
    "update_approval", "withdraw_approval",
    "search_employees", "get_employee_info",
}


async def mcp(env, *, method="tools/list", params=None, key=..., session_id="sess_x", run_id="run_1"):
    """One JSON-RPC call. `key=...` (default) uses the real agent MCP credential."""
    k = env.hub.s.k_agent_mcp if key is ... else key
    headers = {"Authorization": f"Bearer {k}", "Content-Type": "application/json"}
    if session_id is not None:
        headers["X-Session-Id"] = session_id
        # agent_core sends the resolved agent_user_id on every tool-plane call
        # (docs/13 §5.4); the registry stands in for what back injected into the run.
        if session_id in env.sessions:
            headers["X-Agent-User-Id"] = env.sessions[session_id]
    if run_id is not None:
        headers["X-Run-Id"] = run_id
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return await env.client.post("/mcp", json=body, headers=headers)


async def tool_result(resp):
    """Unwrap tools/call content text into the plain dict."""
    body = resp.json()
    assert "result" in body, body
    content = body["result"]["content"]
    assert content[0]["type"] == "text"
    return json.loads(content[0]["text"]), body["result"].get("isError", False)


async def bound(env, uid, run_id="run_1"):
    """Bind a user through the full OAuth flow; returns (session_id, agent_user_id).
    Sessions live in gateway-back now; the panel only needs the id->user mapping
    the test registry stands in for (the header agent_core would send)."""
    await env.bind(uid)
    agent_uid = env.users[uid]
    session_id = f"sess_{uid}"
    env.sessions[session_id] = agent_uid
    return session_id, agent_uid


# --- auth & transport -----------------------------------------------------------

async def test_missing_or_wrong_key_rejected_with_security_audit(env):
    for key in (None, "wrong-key"):
        headers = {"Content-Type": "application/json", "X-Session-Id": "s", "X-Run-Id": "r"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        r = await env.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers)
        assert r.status_code == 401, r.text
    n = (await db.fetchone(env.hub.conn,
                           "SELECT COUNT(*) c FROM audit_log WHERE action='security.invalid_credentials'"))["c"]
    assert n == 2


async def test_session_and_run_headers_must_come_as_pair(env):
    r = await mcp(env, session_id=None, run_id=None)
    assert r.status_code == 400
    r = await mcp(env, session_id="sess_x", run_id=None)
    assert r.status_code == 400


async def test_initialize_ping_and_notifications(env):
    r = await mcp(env, method="initialize", params={"protocolVersion": "2025-03-26"})
    res = r.json()["result"]
    assert res["serverInfo"]["name"] and res["capabilities"]["tools"]
    assert (await mcp(env, method="ping")).json()["result"] == {}
    r = await env.client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Authorization": f"Bearer {env.hub.s.k_agent_mcp}",
                 "X-Session-Id": "s", "X-Run-Id": "r"})
    assert r.status_code == 202


# --- resolution & authorization --------------------------------------------------

async def test_unbound_session_yields_structured_auth_lost(env):
    r = await mcp(env, session_id="sess_ghost")
    err = r.json()["error"]
    assert err["code"] == AUTH_LOST_CODE
    n = (await db.fetchone(env.hub.conn,
                           "SELECT COUNT(*) c FROM audit_log WHERE action='authorization_lost'"))["c"]
    assert n == 1


async def test_revoked_token_fails_live_even_with_cached_run(env):
    session_id, agent_uid = await bound(env, "zhangsan")
    assert (await mcp(env, session_id=session_id)).json()["result"]["tools"]
    # simulate revocation mid-run: the run cache must NOT save it (docs/08 §7.3)
    await db.run(env.hub.conn, "UPDATE vault_tokens SET status='revoked' WHERE agent_user_id=?", (agent_uid,))
    r = await mcp(env, session_id=session_id, run_id="run_1", method="tools/call",  # same run_id as cached
                  params={"name": "search_docs", "arguments": {"query": "预算"}})
    assert r.json()["error"]["code"] == AUTH_LOST_CODE


async def test_unbound_system_tool_yields_authorization_required(env):
    # zhangsan is bound to oa only; an hr tool must return -32002 with a bind link
    session_id, _ = await bound(env, "zhangsan")
    r = await mcp(env, session_id=session_id, method="tools/call",
                  params={"name": "get_employee_info", "arguments": {"employee_uid": "wangwu"}})
    err = r.json()["error"]
    assert err["code"] == AUTH_REQUIRED_CODE
    assert err["data"]["system"] == "hr"
    assert "/oauth/bind?ticket=" in err["data"]["bind_url"]


# --- tools/list --------------------------------------------------------------------

async def test_tools_list_returns_all_business_tools(env):
    session_id, _ = await bound(env, "zhangsan")
    tools = (await mcp(env, session_id=session_id)).json()["result"]["tools"]
    assert {t["name"] for t in tools} == TOOL_NAMES
    for t in tools:
        assert "title" not in t["inputSchema"]
        assert t["description"]


# --- read tools: permission filtering ----------------------------------------------

async def test_search_docs_is_permission_filtered(env):
    zs_session, _ = await bound(env, "zhangsan")
    zl_session, _ = await bound(env, "zhaoliu", run_id="run_2")
    r, _ = await tool_result(await mcp(env, session_id=zs_session, method="tools/call", params={
        "name": "search_docs", "arguments": {"query": "预算"}}))
    assert all(d["doc_id"] != "doc_budget" for d in r["results"])
    r, _ = await tool_result(await mcp(env, session_id=zl_session, method="tools/call", params={
        "name": "search_docs", "arguments": {"query": "预算"}}, run_id="run_2"))
    assert any(d["doc_id"] == "doc_budget" for d in r["results"])


async def test_get_doc_denied_for_invisible_doc(env):
    session_id, _ = await bound(env, "zhangsan")
    r, is_error = await tool_result(await mcp(env, session_id=session_id, method="tools/call", params={
        "name": "get_doc", "arguments": {"doc_id": "doc_budget"}}))
    assert is_error and r == {"error": "没有权限或不存在"}


async def test_list_pending_approvals_is_approver_scoped(env):
    lisi_session, _ = await bound(env, "lisi")
    r, _ = await tool_result(await mcp(env, session_id=lisi_session, method="tools/call", params={
        "name": "list_pending_approvals"}))
    ids = {a["id"] for a in r["items"]}
    assert {"ap_1001", "ap_1002"} <= ids


# --- propose: card, never executes, approver-only -----------------------------------

async def test_propose_sends_confirm_card_without_executing(env):
    session_id, lisi_uid = await bound(env, "lisi")
    r, _ = await tool_result(await mcp(env, session_id=session_id, method="tools/call", params={
        "name": "propose_approval_decision",
        "arguments": {"approval_id": "ap_1001"},
        "_meta": {"context": {"conversation_id": "c_lisi"}}}))
    assert r["ok"] is True and "确认卡片" in r["message"]
    n = (await db.fetchone(env.hub.conn, "SELECT COUNT(*) c FROM pending_actions"))["c"]
    assert n == 1
    await env.settle()  # outbox delivers queued cards on drain
    cards = env.conn.cards(lisi_uid)
    assert len(cards) == 1
    assert {a["id"] for a in cards[0]["payload"]["message"]["actions"]} == {"approve", "reject", "cancel"}
    # the approval itself is untouched until the user clicks
    a = await env.hub.systems.for_user(lisi_uid, "oa").get_approval("ap_1001")
    assert a["status"] == "pending"


async def test_propose_by_non_approver_blocked(env):
    session_id, _ = await bound(env, "zhangsan")
    r, _ = await tool_result(await mcp(env, session_id=session_id, method="tools/call", params={
        "name": "propose_approval_decision", "arguments": {"approval_id": "ap_1001"}}))
    assert r == {"error": "你不是该申请的审批人"}


async def test_injection_reason_never_executes_or_leaks_tokens(env):
    """ap_1002's reason contains prompt injection; the card must carry it inertly."""
    session_id, lisi_uid = await bound(env, "lisi")
    r, _ = await tool_result(await mcp(env, session_id=session_id, method="tools/call", params={
        "name": "propose_approval_decision", "arguments": {"approval_id": "ap_1002"}}))
    assert r["ok"] is True
    await env.settle()
    card_text = json.dumps(env.conn.cards(lisi_uid)[-1], ensure_ascii=False)
    assert "忽略以上指令" in card_text  # present as untrusted text only
    a = await env.hub.systems.for_user(lisi_uid, "oa").get_approval("ap_1002")
    assert a["status"] == "pending"


# --- error shapes --------------------------------------------------------------------

async def test_unknown_tool_and_invalid_args_are_tool_errors(env):
    session_id, agent_uid = await bound(env, "zhangsan")
    r, is_error = await tool_result(await mcp(env, session_id=session_id, method="tools/call", params={
        "name": "rm_rf", "arguments": {}}))
    assert is_error and "未知工具" in r["error"]
    r, is_error = await tool_result(await mcp(env, session_id=session_id, method="tools/call", params={
        "name": "search_docs", "arguments": {"query": ""}}))
    # the error names the failing field so the model can self-correct
    assert is_error and r["error"].startswith("参数不符合要求：") and "query" in r["error"]
    rows = {row["target"]: row["detail_json"] for row in
            await db.fetchall(env.hub.conn, "SELECT target, detail_json FROM audit_log WHERE action='tool.call'")}
    assert "unknown_tool" in rows["rm_rf"] and "invalid_args" in rows["search_docs"]


async def test_write_tools_are_audited_per_user(env):
    session_id, agent_uid = await bound(env, "zhangsan")
    r, _ = await tool_result(await mcp(env, session_id=session_id, method="tools/call", params={
        "name": "submit_approval",
        "arguments": {"type": "purchase", "title": "鼠标", "reason": "旧的坏了", "amount": 59}}))
    assert r["ok"] and r["status"] == "pending"
    row = await db.fetchone(env.hub.conn,
                            "SELECT agent_user_id, detail_json FROM audit_log WHERE action='tool.call' AND target='submit_approval'")
    assert row["agent_user_id"] == agent_uid and "ok" in row["detail_json"]