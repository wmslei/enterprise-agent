import asyncio
import json

import pytest

from agent_core import db
from agent_core.llm.mock import call, text

pytestmark = pytest.mark.anyio


async def count(env, where="1=1"):
    return (await db.fetchone(env.core.conn, f"SELECT COUNT(*) c FROM {where}"))["c"]


async def disable(env, uid):
    r = await env.webhook("internal", "user.disabled", {"uid": uid})
    assert r.status_code == 202
    await env.settle()


async def test_disable_cancels_run_clears_queue_revokes_and_supersedes(env):
    await env.bind("lisi")
    uid = env.users["lisi"]
    await env.webhook("internal", "approval.created",
                      {"approval_id": "ap_1001", "version": 1, "approver_uid": "lisi", "applicant_uid": "zhangsan"})
    await env.settle()
    gate = asyncio.Event()

    async def block(messages, tools):
        await gate.wait()
        return text("never")

    env.llm.script.append(block)
    await env.message("lisi", "慢任务")
    await env.core.inbox.drain()
    await asyncio.sleep(0.05)
    await env.message("lisi", "排队的消息")
    await env.core.inbox.drain()
    await disable(env, "lisi")
    await env.core.runs.drain()
    assert await env.core.identity.status(uid) == "disabled"
    assert await env.core.vault.status(uid) == "revoked"
    assert not env.core.runs.is_busy(uid)
    assert [r["status"] for r in await db.fetchall(
        env.core.conn, "SELECT status FROM pending_actions")] == ["superseded"]
    assert "never" not in "".join(env.conn.texts(uid))


async def test_disabled_user_gets_notice_rate_limited(env, advance):
    await env.bind("lisi")
    uid = env.users["lisi"]
    await disable(env, "lisi")
    for _ in range(3):
        await env.message("lisi", "在吗")
    await env.settle()
    assert env.conn.texts(uid).count("账号不可用，请联系管理员。") == 1
    assert env.llm.calls == []
    advance(env.core.s.notice_interval + 1)
    await env.message("lisi", "在吗")
    await env.settle()
    assert env.conn.texts(uid).count("账号不可用，请联系管理员。") == 2


async def test_enable_sends_reauth_link_and_reauth_restores(env):
    await env.bind("lisi")
    uid = env.users["lisi"]
    await disable(env, "lisi")
    await env.webhook("internal", "user.enabled", {"uid": "lisi"})
    await env.settle()
    assert await env.core.identity.status(uid) == "active"
    assert any("/oauth/reauth?ticket=" in t for t in env.conn.texts(uid))
    assert await env.core.vault.status(uid) == "revoked"


async def test_disable_is_idempotent_and_unknown_user_ignored(env):
    await env.bind("lisi")
    await disable(env, "lisi")
    await disable(env, "lisi")
    await disable(env, "nobody")
    assert await count(env, "audit_log WHERE action='agent_user.disabled'") == 1


# --- outbox -----------------------------------------------------------------


async def test_outbox_retries_with_backoff_and_same_msg_id(env, advance):
    await env.bind("lisi")
    uid = env.users["lisi"]
    env.conn.send_status = 503
    await env.core.reply(uid, "hello")
    await env.core.outbox.process_due()
    assert env.conn.to(uid) == []
    row = await db.fetchone(env.core.conn, "SELECT * FROM outbox")
    assert row["status"] == "pending" and row["attempts"] == 1
    await env.core.outbox.process_due()  # not due yet
    assert (await db.fetchone(env.core.conn, "SELECT attempts FROM outbox"))["attempts"] == 1
    env.conn.send_status = None
    advance(2)
    await env.core.outbox.process_due()
    (m,) = env.conn.to(uid)
    assert m["payload"]["msg_id"] == row["msg_id"]
    assert (await db.fetchone(env.core.conn, "SELECT status FROM outbox"))["status"] == "sent"


async def test_outbox_keeps_per_user_order_with_head_of_line_blocking(env, advance):
    await env.bind("lisi")
    uid = env.users["lisi"]
    env.conn.send_status = 503
    for i in range(3):
        await env.core.reply(uid, f"m{i}")
    await env.core.outbox.process_due()
    assert env.conn.to(uid) == []
    env.conn.send_status = None
    advance(2)
    await env.core.outbox.process_due()
    assert env.conn.texts(uid) == ["m0", "m1", "m2"]


async def test_outbox_dead_after_no_binding_and_audited(env):
    await env.bind("lisi")
    uid = env.users["lisi"]
    env.conn.no_binding.add(uid)
    await env.core.reply(uid, "x")
    await env.core.outbox.process_due()
    assert (await db.fetchone(env.core.conn, "SELECT status FROM outbox"))["status"] == "dead"
    assert await count(env, "audit_log WHERE action='outbox.dead'") == 1


async def test_outbox_dead_after_max_attempts_unblocks_queue(env, advance):
    await env.bind("lisi")
    uid = env.users["lisi"]
    env.conn.send_status = 503
    await env.core.reply(uid, "doomed")
    for _ in range(12):
        await env.core.outbox.process_due()
        advance(700)
    assert (await db.fetchone(env.core.conn, "SELECT status FROM outbox"))["status"] == "dead"
    env.conn.send_status = None
    await env.core.reply(uid, "next")
    await env.core.outbox.process_due()
    assert env.conn.texts(uid) == ["next"]


# --- audit ------------------------------------------------------------------


async def test_audit_chain_verifies_and_detects_tampering(env):
    await env.bind("lisi")
    await env.message("lisi", "你好")
    await env.settle()
    assert await count(env, "audit_log") > 0
    assert await env.core.audit.verify() == (True, None)
    await db.run(env.core.conn, "UPDATE audit_log SET action='x' WHERE id=(SELECT MIN(id)+1 FROM audit_log)")
    ok, bad = await env.core.audit.verify()
    assert not ok and bad is not None


async def test_audit_never_stores_secrets(env):
    await env.bind("lisi")
    tok = await env.core.vault.get_access_token(env.users["lisi"])
    await env.core.audit.write(env.users["lisi"], "core", "t", None, {"access_token": tok, "ok": 1, "content": "secret text"})
    blob = json.dumps([dict(r) for r in await db.fetchall(env.core.conn, "SELECT * FROM audit_log")], default=str)
    assert tok not in blob and "secret text" not in blob
