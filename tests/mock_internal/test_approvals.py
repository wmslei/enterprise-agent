import pytest

from common.errors import ApiError
from mock_internal import db, users
from mock_internal.approvals import service
from mock_internal.events import outbox

pytestmark = pytest.mark.anyio


async def first_pending(client, auth):
    items = (await client.get(
        "/oa/api/approvals?role=approver&status=pending", headers=await auth("lisi"))).json()["items"]
    return items[-1]  # oldest: zhangsan's purchase request


async def decide(client, auth, uid, ap, version, decision="approve", key="k1"):
    return await client.post(f"/oa/api/approvals/{ap}/decision", headers={**(await auth(uid)), "Idempotency-Key": key},
                             json={"decision": decision, "version": version})


async def test_pending_list_only_contains_own_approvals(client, auth):
    items = (await client.get(
        "/oa/api/approvals?role=approver&status=pending", headers=await auth("lisi"))).json()["items"]
    assert len(items) == 3 and all(i["approver_uid"] == "lisi" for i in items)
    assert (await client.get("/oa/api/approvals?role=approver", headers=await auth("wangwu"))).json()["items"] == []


async def test_create_sets_manager_as_approver_and_emits_event(client, auth, conn):
    r = await client.post(
        "/oa/api/approvals", headers=await auth("wangwu"), json={"type": "purchase", "title": "椅子", "amount": 10})
    assert r.status_code == 201 and r.json()["approver_uid"] == "lisi" and r.json()["version"] == 1
    ev = await db.fetchall(conn, "SELECT type FROM event_outbox")
    assert [e["type"] for e in ev] == ["approval.created"]


async def test_create_without_manager_fails(client, auth):
    r = await client.post("/oa/api/approvals", headers=await auth("lisi"), json={"type": "leave", "title": "x"})
    assert r.status_code == 422


async def test_self_approval_is_rejected(conn):
    await db.run(conn, "UPDATE users SET manager_uid='wangwu' WHERE uid='wangwu'")
    with pytest.raises(ApiError) as e:
        await service.create(conn, await users.principal_for_uid(conn, "wangwu"), "leave", "x", "", None)
    assert e.value.details["reason"] == "self_approval"


async def test_only_designated_approver_can_decide(client, auth):
    ap = await first_pending(client, auth)
    assert (await decide(client, auth, "zhangsan", ap["id"], ap["version"])).status_code == 403  # applicant, can see
    assert (await decide(client, auth, "zhaoliu", ap["id"], ap["version"])).status_code == 404  # unrelated: invisible


async def test_unrelated_user_gets_404_on_direct_access(client, auth):
    ap = await first_pending(client, auth)
    assert (await client.get(f"/oa/api/approvals/{ap['id']}", headers=await auth("zhaoliu"))).status_code == 404
    assert (await client.get(f"/oa/api/approvals/{ap['id']}", headers=await auth("zhangsan"))).status_code == 200


async def test_decision_success_then_terminal_conflict(client, auth, conn):
    ap = await first_pending(client, auth)
    r = await decide(client, auth, "lisi", ap["id"], ap["version"])
    assert r.status_code == 200 and r.json()["status"] == "approved" and r.json()["version"] == ap["version"] + 1
    r2 = await decide(client, auth, "lisi", ap["id"], r.json()["version"], key="k2")
    assert r2.status_code == 409 and r2.json()["error"]["code"] == "conflict"
    hist = await db.fetchall(
        conn, "SELECT action FROM approval_history WHERE approval_id=? ORDER BY id", ap["id"])
    assert [h["action"] for h in hist] == ["create", "approve"]


async def test_edit_bumps_version_and_stale_decision_conflicts(client, auth):
    ap = await first_pending(client, auth)
    r = await client.patch(f"/oa/api/approvals/{ap['id']}", headers=await auth("zhangsan"), json={"amount": 99999})
    assert r.status_code == 200 and r.json()["version"] == ap["version"] + 1
    stale = await decide(client, auth, "lisi", ap["id"], ap["version"])
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "version_conflict"
    assert stale.json()["error"]["details"]["current_version"] == ap["version"] + 1


async def test_idempotency_key_replays_first_result(client, auth, conn):
    ap = await first_pending(client, auth)
    a = await decide(client, auth, "lisi", ap["id"], ap["version"], key="same")
    b = await decide(client, auth, "lisi", ap["id"], ap["version"], key="same")
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    n = await db.fetchone(
        conn, "SELECT COUNT(*) c FROM approval_history WHERE approval_id=? AND action='approve'", ap["id"])
    assert n["c"] == 1


async def test_idempotency_key_required(client, auth):
    ap = await first_pending(client, auth)
    r = await client.post(f"/oa/api/approvals/{ap['id']}/decision", headers=await auth("lisi"),
                          json={"decision": "approve", "version": ap["version"]})
    assert r.status_code == 400


async def test_withdraw_by_applicant_only(client, auth):
    ap = await first_pending(client, auth)
    assert (await client.post(f"/oa/api/approvals/{ap['id']}/withdraw", headers=await auth("lisi"))).status_code == 403
    r = await client.post(f"/oa/api/approvals/{ap['id']}/withdraw", headers=await auth("zhangsan"))
    assert r.status_code == 200 and r.json()["status"] == "withdrawn"


async def test_decision_ignores_self_reported_identity(client, auth):
    ap = await first_pending(client, auth)
    r = await client.post(f"/oa/api/approvals/{ap['id']}/decision?uid=lisi&user_id=lisi",
                          headers={**(await auth("zhangsan")), "Idempotency-Key": "x", "X-User": "lisi"},
                          json={"decision": "approve", "version": ap["version"], "uid": "lisi"})
    assert r.status_code == 403


async def test_failed_decision_leaves_no_history_or_event(client, auth, conn):
    ap = await first_pending(client, auth)
    before = (await db.fetchone(conn, "SELECT COUNT(*) c FROM event_outbox"))["c"]
    await decide(client, auth, "lisi", ap["id"], ap["version"] + 5)  # version_conflict
    assert (await db.fetchone(conn, "SELECT COUNT(*) c FROM event_outbox"))["c"] == before
    assert (await db.fetchone(conn, "SELECT status FROM approvals WHERE id=?", ap["id"]))["status"] == "pending"


async def test_transaction_rolls_back_all_three_writes(conn, monkeypatch):
    p = await users.principal_for_uid(conn, "lisi")
    ap = await db.fetchone(conn, "SELECT id,version FROM approvals WHERE approver_uid='lisi'")
    monkeypatch.setattr(outbox, "enqueue", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        await service.decide(conn, p, ap["id"], "approve", ap["version"], None, "k")
    row = await db.fetchone(conn, "SELECT status,version FROM approvals WHERE id=?", ap["id"])
    assert (row["status"], row["version"]) == ("pending", ap["version"])
    assert (await db.fetchone(
        conn, "SELECT COUNT(*) c FROM approval_history WHERE action='approve'"))["c"] == 0
    assert (await db.fetchone(conn, "SELECT COUNT(*) c FROM idempotency_keys"))["c"] == 0


async def test_pagination(client, auth):
    h = await auth("lisi")
    page1 = (await client.get("/oa/api/approvals?role=approver&limit=2", headers=h)).json()
    assert len(page1["items"]) == 2 and page1["next_cursor"]
    page2 = (await client.get(f"/oa/api/approvals?role=approver&limit=2&cursor={page1['next_cursor']}",
                              headers=h)).json()
    assert len(page2["items"]) == 1 and page2["next_cursor"] is None