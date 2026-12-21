import pytest

from control_plane import db

pytestmark = pytest.mark.anyio


async def count(env, where="1=1"):
    return (await db.fetchone(env.hub.conn, f"SELECT COUNT(*) c FROM {where}"))["c"]


async def disable(env, uid):
    r = await env.webhook("internal", "user.disabled", {"uid": uid})
    assert r.status_code == 202
    await env.settle()


async def test_disable_revokes_supersedes_and_deletes_session(env):
    await env.bind("lisi")
    uid = env.users["lisi"]
    await env.webhook("internal", "approval.created",
                      {"approval_id": "ap_1001", "version": 1, "approver_uid": "lisi",
                       "applicant_uid": "zhangsan"})
    await env.settle()
    await env.message("lisi", "你好")
    await env.settle()
    assert env.agent.messages  # a session exists and received the message
    await disable(env, "lisi")
    assert await env.hub.identity.status(uid) == "disabled"
    assert await env.hub.vault.status(uid) == "revoked"
    assert [r["status"] for r in await db.fetchall(
        env.hub.conn, "SELECT status FROM pending_actions")] == ["superseded"]
    assert env.agent.deleted  # the agent session was deleted
    assert "账号已停用，此确认已失效" in "".join(env.conn.texts(uid))


async def test_disabled_user_gets_notice_rate_limited(env, advance):
    await env.bind("lisi")
    uid = env.users["lisi"]
    await disable(env, "lisi")
    for _ in range(3):
        await env.message("lisi", "在吗")
    await env.settle()
    assert env.conn.texts(uid).count("账号不可用，请联系管理员。") == 1
    assert env.agent.messages == []  # nothing reaches the agent while disabled
    advance(env.hub.s.notice_interval + 1)
    await env.message("lisi", "在吗")
    await env.settle()
    assert env.conn.texts(uid).count("账号不可用，请联系管理员。") == 2


async def test_enable_sends_reauth_link(env):
    await env.bind("lisi")
    uid = env.users["lisi"]
    await disable(env, "lisi")
    await env.webhook("internal", "user.enabled", {"uid": "lisi"})
    await env.settle()
    assert await env.hub.identity.status(uid) == "active"
    assert any("/oauth/reauth?ticket=" in t for t in env.conn.texts(uid))
    assert await env.hub.vault.status(uid) == "revoked"  # re-authorization still required


async def test_disable_is_idempotent_and_unknown_user_ignored(env):
    await env.bind("lisi")
    await disable(env, "lisi")
    await disable(env, "lisi")
    await disable(env, "nobody")
    assert await count(env, "audit_log WHERE action='agent_user.disabled'") == 1


async def test_binding_removal_deletes_session_when_no_bindings_left(env):
    await env.bind("lisi")
    uid = env.users["lisi"]
    await env.message("lisi", "你好")
    await env.settle()
    assert env.agent.messages
    # binding.removed is a connection event; remaining_bindings=0 means the last channel is gone
    await env.webhook("connection", "binding.removed",
                      {"agent_user_id": uid, "channel": "feishu", "reason": "offboarding",
                       "remaining_bindings": 0})
    await env.settle()
    assert env.agent.deleted