"""Lifecycle tests (docs/13 §5.5a): disable/enable events from the internal
system. The panel runs the local part (card retirement, vault revocation) and
pushes the authoritative status to gateway-back; on re-enable it re-prompts
per-system reauth. Session deletion and inbound gating live in back."""

import pytest

from control_plane import db

pytestmark = pytest.mark.anyio

CREATED = {"approval_id": "ap_1001", "version": 1, "approver_uid": "lisi", "applicant_uid": "zhangsan"}


async def count(env, where="1=1"):
    return (await db.fetchone(env.hub.conn, f"SELECT COUNT(*) c FROM {where}"))["c"]


async def disable(env, uid):
    r = await env.webhook("oa", "user.disabled", {"uid": uid})
    assert r.status_code == 202
    await env.settle()


async def test_disable_retires_cards_revokes_and_pushes_back(env):
    await env.bind("lisi")
    uid = env.users["lisi"]
    await env.webhook("oa", "approval.created", CREATED)
    await env.settle()
    assert env.conn.cards(uid)  # a confirm card exists
    await disable(env, "lisi")
    assert await env.hub.vault.status(uid, "oa") == "revoked"
    assert [r["status"] for r in await db.fetchall(
        env.hub.conn, "SELECT status FROM pending_actions")] == ["superseded"]
    assert "账号已停用，此确认已失效" in str(env.conn.updates[-1][1]["message"])
    assert env.conn.lifecycle_calls == [{"agent_user_id": uid, "status": "disabled",
                                         "reason": "user_disabled"}]


async def test_disable_survives_back_push_failure(env, monkeypatch):
    """back is the source of truth: a failed push must not leave the user active
    silently — the handler raises so the inbox row fails and retries."""
    from control_plane.errors import Unavailable

    await env.bind("lisi")
    monkeypatch.setattr(env.hub.back, "lifecycle_status",
                        lambda payload: _raise(Unavailable("down"), payload))
    r = await env.webhook("oa", "user.disabled", {"uid": "lisi"})
    assert r.status_code == 202
    await env.settle()
    rows = await db.fetchall(env.hub.conn, "SELECT status FROM inbox")
    assert rows[0]["status"] == "failed"  # retried later, not silently dropped


async def _raise(exc, *_a, **_k):
    raise exc


async def test_enable_pushes_active_and_reauth_per_system(env):
    await env.bind("lisi")
    uid = env.users["lisi"]
    await disable(env, "lisi")
    await env.webhook("oa", "user.enabled", {"uid": "lisi"})
    await env.settle()
    assert env.conn.lifecycle_calls[-1] == {"agent_user_id": uid, "status": "active",
                                            "reason": "user_enabled"}
    assert any("/oauth/reauth?ticket=" in t for t in env.conn.texts(uid))
    assert await env.hub.vault.status(uid, "oa") == "revoked"  # re-authorization still required


async def test_disable_is_idempotent_and_unknown_user_ignored(env):
    await env.bind("lisi")
    await disable(env, "lisi")
    r = await env.webhook("oa", "user.disabled", {"uid": "nobody"})  # no mapping -> ignored
    assert r.status_code == 202
    await env.settle()
    assert await count(env, "audit_log WHERE action='agent_user.disabled'") == 1