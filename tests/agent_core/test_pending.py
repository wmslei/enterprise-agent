import json

import pytest

from agent_core import db
from agent_core.handlers import approvals
from agent_core.llm.mock import text

pytestmark = pytest.mark.anyio

CREATED = {"approval_id": "ap_1001", "version": 1, "approver_uid": "lisi", "applicant_uid": "zhangsan"}


async def status(env, id_="ap_1001"):
    return (await db.fetchone(env.mi, "SELECT status FROM approvals WHERE id=?", id_))["status"]


async def pa(env):
    return [dict(r) for r in await db.fetchall(
        env.core.conn, "SELECT * FROM pending_actions ORDER BY created_at, rowid")]


async def created(env, data=CREATED, event_id=None):
    r = await env.webhook("internal", "approval.created", data, event_id=event_id)
    assert r.status_code == 202
    await env.settle()


async def test_created_pushes_card_and_click_executes_without_llm(env):
    await env.bind("lisi")
    await created(env)
    (card,) = env.conn.cards(env.users["lisi"])
    assert card["payload"]["delivery"]["mode"] == "push"
    (tok,) = env.tokens_of("lisi")
    await env.click("lisi", tok, "approve")
    await env.settle()
    assert await status(env) == "approved"
    assert env.llm.calls == []
    assert (await pa(env))[0]["status"] == "executed"
    assert env.conn.updates and env.conn.updates[-1][1]["message"]["type"] == "action_result"


async def test_duplicate_event_sends_one_card(env):
    await env.bind("lisi")
    await created(env, event_id="evt_same")
    await created(env, event_id="evt_same")
    assert len(env.tokens_of("lisi")) == 1


async def test_clicker_mismatch_rejected_with_security_audit(env):
    await env.bind("lisi")
    await env.bind("zhangsan")
    await created(env)
    (tok,) = env.tokens_of("lisi")
    await env.click("lisi", tok, "approve", as_uid="zhangsan")
    await env.settle()
    assert await status(env) == "pending"
    assert (await db.fetchone(
        env.core.conn, "SELECT COUNT(*) c FROM audit_log WHERE action='security.token_owner_mismatch'"))["c"] == 1


async def test_disallowed_action_and_unknown_token_rejected(env):
    await env.bind("lisi")
    await created(env)
    (tok,) = env.tokens_of("lisi")
    await env.click("lisi", tok, "delete_all")
    await env.click("lisi", "tok_nonexistent", "approve")
    await env.settle()
    assert await status(env) == "pending"
    actions = {r["action"] for r in await db.fetchall(env.core.conn, "SELECT action FROM audit_log")}
    assert {"security.action_not_allowed", "security.unknown_token"} <= actions


async def test_concurrent_double_click_decides_once(env):
    await env.bind("lisi")
    await created(env)
    (tok,) = env.tokens_of("lisi")
    await env.click("lisi", tok, "approve")
    await env.click("lisi", tok, "approve")
    await env.settle()
    assert await status(env) == "approved"
    decides = (await db.fetchone(
        env.core.conn, "SELECT COUNT(*) c FROM audit_log WHERE action='pending.clicked'"))["c"]
    assert decides == 1
    assert "已处理" in env.conn.texts(env.users["lisi"])


async def test_reject_button_executes_reject(env):
    await env.bind("lisi")
    await created(env)
    (tok,) = env.tokens_of("lisi")
    await env.click("lisi", tok, "reject")
    await env.settle()
    assert await status(env) == "rejected"


async def test_expired_card_cannot_execute(env, advance):
    await env.bind("lisi")
    await created(env)
    (tok,) = env.tokens_of("lisi")
    advance(env.core.s.pending_ttl + 5)
    await env.click("lisi", tok, "approve")
    await env.settle()
    assert await status(env) == "pending"
    assert (await pa(env))[0]["status"] == "expired"


async def test_maintenance_expires_due_cards(env, advance):
    await env.bind("lisi")
    await created(env)
    advance(env.core.s.pending_ttl + 5)
    await env.core.maintenance_once()
    await env.settle()
    assert (await pa(env))[0]["status"] == "expired"
    assert env.conn.updates[-1][1]["message"]["type"] == "action_result"


async def test_amount_changed_before_click_supersedes_and_reissues(env):
    await env.bind("lisi")
    await created(env)
    (tok,) = env.tokens_of("lisi")
    await env.mi_exec("UPDATE approvals SET amount=99999, version=version+1 WHERE id='ap_1001'")
    await env.click("lisi", tok, "approve")
    await env.settle()
    assert await status(env) == "pending"
    rows = await pa(env)
    assert [r["status"] for r in rows] == ["superseded", "pending"]
    assert len(env.tokens_of("lisi")) == 2


async def test_network_error_keeps_executing_and_retries_with_same_key(env, advance):
    await env.bind("lisi")
    await created(env)
    (tok,) = env.tokens_of("lisi")
    calls = []

    class Flaky:
        def __init__(self, inner):
            self.inner = inner

        async def get_approval(self, i):
            return await self.inner.get_approval(i)

        async def decide(self, *a):
            calls.append(a[-1])
            if len(calls) == 1:
                from agent_core.errors import Unavailable
                raise Unavailable("down")
            return await self.inner.decide(*a)

    orig = env.core.internal.for_user
    env.core.internal.for_user = lambda uid: Flaky(orig(uid))
    await env.click("lisi", tok, "approve")
    await env.settle()
    assert (await pa(env))[0]["status"] == "executing" and await status(env) == "pending"
    advance(env.core.s.executing_retry_after + 1)
    await approvals.recover_executing(env.core)
    assert await status(env) == "approved"
    assert len(calls) == 2 and calls[0] == calls[1]


async def test_changed_event_invalidates_cards(env):
    await env.bind("lisi")
    await created(env)
    base = {"approval_id": "ap_1001", "operator_uid": "zhangsan", "applicant_uid": "zhangsan"}
    # older/equal version: ignored
    await env.webhook("internal", "approval.changed", {**base, "version": 1, "status": "withdrawn"})
    await env.settle()
    assert (await pa(env))[0]["status"] == "pending"
    # unrelated approval: ignored
    await env.webhook("internal", "approval.changed", {**base, "approval_id": "ap_1003", "version": 5, "status": "withdrawn"})
    await env.settle()
    assert (await pa(env))[0]["status"] == "pending"
    await env.webhook("internal", "approval.changed", {**base, "version": 3, "status": "withdrawn"})
    await env.settle()
    assert (await pa(env))[0]["status"] == "superseded"
    assert "撤回" in str(env.conn.updates[-1][1]["message"])


async def test_processed_in_internal_system_updates_card(env):
    await env.bind("lisi")
    await created(env)
    await env.webhook("internal", "approval.changed", {"approval_id": "ap_1001", "version": 2, "status": "approved",
                                                       "operator_uid": "lisi", "applicant_uid": "zhangsan"})
    await env.settle()
    assert (await pa(env))[0]["status"] == "superseded"
    assert "你" in str(env.conn.updates[-1][1]["message"])


async def test_stale_created_event_is_dropped(env):
    await env.bind("lisi")
    await env.mi_exec("UPDATE approvals SET version=5 WHERE id='ap_1001'")
    await created(env, {**CREATED, "version": 1})
    assert await pa(env) == [] and env.tokens_of("lisi") == []


async def test_non_approver_gets_no_card(env):
    await env.bind("wangwu")
    await created(env, {**CREATED, "approver_uid": "wangwu"})
    assert env.tokens_of("wangwu") == []


async def test_ai_summary_is_optional_and_label_prefixed(env):
    env.core.s.approval_ai_summary = True
    env.llm.script.append(text("采购 5 台笔记本"))
    await env.bind("lisi")
    await created(env)
    msg = env.conn.cards(env.users["lisi"])[0]["payload"]["message"]
    assert "AI 摘要" in msg["summary"] and "采购 5 台笔记本" in msg["summary"]
    assert len(env.llm.calls) == 1 and env.llm.calls[0][1] == []  # no tools offered


async def test_leader_write_still_needs_card(env):
    await env.bind("lisi")
    from agent_core.llm.mock import call
    env.llm.script += [call("propose_approval_decision", approval_id="ap_1001", decision="approve"), text("请确认")]
    await env.message("lisi", "批准采购")
    await env.settle()
    assert await status(env) == "pending"
    (tok,) = env.tokens_of("lisi")
    await env.click("lisi", tok, "approve")
    await env.settle()
    assert await status(env) == "approved"


async def test_propose_without_decision_card_has_both_buttons(env):
    await env.bind("lisi")
    from agent_core.llm.mock import call
    env.llm.script += [call("propose_approval_decision", approval_id="ap_1001"), text("卡片已发出")]
    await env.message("lisi", "帮我处理一下采购审批")
    await env.settle()
    assert await status(env) == "pending"
    msg = env.conn.cards(env.users["lisi"])[0]["payload"]["message"]
    assert [a["id"] for a in msg["actions"]] == ["approve", "reject", "cancel"]
    (tok,) = env.tokens_of("lisi")
    await env.click("lisi", tok, "reject")
    await env.settle()
    assert await status(env) == "rejected"


async def test_card_run_suppresses_trailing_text_and_recalls_placeholder(env):
    import asyncio
    env.core.s.placeholder_delay = 0  # let the placeholder fire before the run ends
    await env.bind("lisi")
    from agent_core.llm.mock import call
    env.llm.script += [call("propose_approval_decision", approval_id="ap_1001"), text("卡片已发出，请确认")]
    await env.message("lisi", "帮我处理一下采购审批")
    await asyncio.sleep(0.1)
    await env.settle()
    assert await status(env) == "pending"
    types = [m["current"]["type"] for m in env.conn.to(env.users["lisi"])]
    assert "confirm_request" in types
    assert "卡片已发出，请确认" not in env.conn.texts("lisi")  # no duplicate trailing text
    assert "deleted" in types  # the 正在处理… placeholder was recalled


async def test_applicant_notified_on_decision(env):
    import json

    await env.bind("lisi")
    await env.bind("zhangsan")
    await created(env)
    (tok,) = env.tokens_of("lisi")
    await env.click("lisi", tok, "approve")
    await env.settle()
    assert await status(env) == "approved"
    # the changed event sits in the mock's outbox (worker disabled in tests); deliver it manually
    evt = await db.fetchone(
        env.mi, "SELECT data_json FROM event_outbox WHERE type='approval.changed' ORDER BY rowid DESC LIMIT 1")
    await env.webhook("internal", "approval.changed", json.loads(evt["data_json"]))
    await env.settle()
    assert any("采购办公电脑" in t and "同意" in t for t in env.conn.texts(env.users["zhangsan"]))


async def test_applicant_not_notified_for_own_actions(env):
    # withdraw/edit are done by the applicant themselves: no notification back to them
    await env.bind("zhangsan")
    await created(env, {**CREATED, "approver_uid": "lisi"})
    before = len(env.conn.to(env.users["zhangsan"]))
    await env.webhook("internal", "approval.changed",
                      {"approval_id": "ap_1001", "version": 2, "status": "withdrawn",
                       "operator_uid": "zhangsan", "applicant_uid": "zhangsan"})
    await env.settle()
    assert len(env.conn.to(env.users["zhangsan"])) == before


async def test_submit_approval_tool_creates_and_approver_gets_card(env):
    import json

    await env.bind("zhangsan")
    await env.bind("lisi")
    from agent_core.llm.mock import call
    env.llm.script += [call("submit_approval", type="leave", title="十一休假申请", reason="家中有事"),
                       text("已提交，请等审批")]
    await env.message("zhangsan", "帮我提交一个休假申请")
    await env.settle()
    row = await db.fetchone(
        env.mi, "SELECT * FROM approvals WHERE applicant_uid='zhangsan' ORDER BY seq DESC LIMIT 1")
    assert row["title"] == "十一休假申请" and row["status"] == "pending"
    assert row["approver_uid"] == "lisi"
    # the created event sits in the mock's outbox (worker disabled in tests); deliver it manually
    evt = await db.fetchone(
        env.mi, "SELECT data_json FROM event_outbox WHERE type='approval.created' ORDER BY rowid DESC LIMIT 1")
    await env.webhook("internal", "approval.created", json.loads(evt["data_json"]))
    await env.settle()
    assert env.tokens_of("lisi")  # approver received the confirm card


async def test_list_my_approvals_shows_own_submissions(env):
    """Handler-level: the applicant role wiring returns zhangsan's own submissions."""
    from agent_core.tools.builtin import ListMyApprovalsArgs, list_my_approvals
    from agent_core.tools.registry import ToolContext

    await env.bind("zhangsan")
    uid = env.users["zhangsan"]
    ctx = ToolContext(uid, "run_test", env.core.internal.for_user(uid), env.core,
                      context={"conversation_id": "c_test", "scope": "direct", "channel_metadata": {}})
    r = await list_my_approvals(ctx, ListMyApprovalsArgs())
    seeded = {row["id"] for row in await db.fetchall(env.mi, "SELECT id FROM approvals WHERE applicant_uid='zhangsan'")}
    assert seeded, "seed data missing"
    assert seeded <= {item["id"] for item in r["items"]}
    # status filter passes through
    r2 = await list_my_approvals(ctx, ListMyApprovalsArgs(status="withdrawn"))
    assert all(item["status"] == "withdrawn" for item in r2["items"])


async def test_update_approval_tool_edits_own_pending(env):
    from agent_core.llm.mock import call, text

    await env.bind("zhangsan")
    env.llm.script += [call("update_approval", approval_id="ap_1001", title="采购办公电脑（改）"),
                       text("已修改")]
    await env.message("zhangsan", "把 ap_1001 的标题改成 采购办公电脑（改）")
    await env.settle()
    row = await db.fetchone(env.mi, "SELECT title, version FROM approvals WHERE id='ap_1001'")
    assert row["title"] == "采购办公电脑（改）" and row["version"] == 2
    audited = await db.fetchone(
        env.core.conn, "SELECT detail_json FROM audit_log WHERE action='tool.call' AND target='update_approval'")
    assert json.loads(audited["detail_json"])["status"] == "ok"


async def test_withdraw_approval_tool_marks_withdrawn(env):
    from agent_core.llm.mock import call, text

    await env.bind("zhangsan")
    env.llm.script += [call("withdraw_approval", approval_id="ap_1001"), text("已撤回")]
    await env.message("zhangsan", "撤回 ap_1001")
    await env.settle()
    row = await db.fetchone(env.mi, "SELECT status FROM approvals WHERE id='ap_1001'")
    assert row["status"] == "withdrawn"


async def test_edit_of_pending_approval_reissues_card(env):
    """An edit (status still pending) cancels the old card and immediately re-issues with new content."""
    await env.bind("lisi")
    await created(env)
    old_token = env.tokens_of("lisi")[-1]
    await env.mi_exec("UPDATE approvals SET title='采购办公电脑（改）', version=2 WHERE id='ap_1001'")
    await env.webhook("internal", "approval.changed",
                      {"approval_id": "ap_1001", "version": 2, "status": "pending",
                       "operator_uid": "zhangsan", "applicant_uid": "zhangsan"})
    await env.settle()
    assert [r["status"] for r in await pa(env)] == ["superseded", "pending"]
    tokens = env.tokens_of("lisi")
    assert len(tokens) == 2 and tokens[1] != old_token
    assert "已按最新内容重新发送" in str(env.conn.updates[-1][1]["message"])
    assert "（改）" in json.dumps(env.conn.cards(env.users["lisi"])[-1], ensure_ascii=False)


async def test_edit_reissue_keeps_original_actions(env):
    """Re-issued card after an edit keeps the original action set (model-issued cards carry cancel)."""
    await env.bind("lisi")
    uid = env.users["lisi"]
    approval = await env.core.internal.for_user(uid).get_approval("ap_1001")
    await approvals.issue_card(env.core, uid, approval, ["approve", "reject", "cancel"], "run:test")
    await env.settle()
    await env.mi_exec("UPDATE approvals SET version=2 WHERE id='ap_1001'")
    await env.webhook("internal", "approval.changed",
                      {"approval_id": "ap_1001", "version": 2, "status": "pending",
                       "operator_uid": "zhangsan", "applicant_uid": "zhangsan"})
    await env.settle()
    assert [r["status"] for r in await pa(env)] == ["superseded", "pending"]
    new_card = env.conn.cards(uid)[-1]["payload"]["message"]
    assert [a["id"] for a in new_card["actions"]] == ["approve", "reject", "cancel"]
