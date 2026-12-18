import pytest

from common.errors import ApiError
from mock_internal import users
from mock_internal.approvals import service
from mock_internal.events import outbox


def first_pending(client, auth):
    items = client.get("/api/approvals?role=approver&status=pending", headers=auth("lisi")).json()["items"]
    return items[-1]  # oldest: zhangsan's purchase request


def decide(client, auth, uid, ap, version, decision="approve", key="k1"):
    return client.post(f"/api/approvals/{ap}/decision", headers={**auth(uid), "Idempotency-Key": key},
                       json={"decision": decision, "version": version})


def test_pending_list_only_contains_own_approvals(client, auth):
    items = client.get("/api/approvals?role=approver&status=pending", headers=auth("lisi")).json()["items"]
    assert len(items) == 3 and all(i["approver_uid"] == "lisi" for i in items)
    assert client.get("/api/approvals?role=approver", headers=auth("wangwu")).json()["items"] == []


def test_create_sets_manager_as_approver_and_emits_event(client, auth, conn):
    r = client.post("/api/approvals", headers=auth("wangwu"), json={"type": "purchase", "title": "椅子", "amount": 10})
    assert r.status_code == 201 and r.json()["approver_uid"] == "lisi" and r.json()["version"] == 1
    ev = conn.execute("SELECT type FROM event_outbox").fetchall()
    assert [e["type"] for e in ev] == ["approval.created"]


def test_create_without_manager_fails(client, auth):
    r = client.post("/api/approvals", headers=auth("lisi"), json={"type": "leave", "title": "x"})
    assert r.status_code == 422


def test_self_approval_is_rejected(conn):
    conn.execute("UPDATE users SET manager_uid='wangwu' WHERE uid='wangwu'")
    with pytest.raises(ApiError) as e:
        service.create(conn, users.principal_for_uid(conn, "wangwu"), "leave", "x", "", None)
    assert e.value.details["reason"] == "self_approval"


def test_only_designated_approver_can_decide(client, auth):
    ap = first_pending(client, auth)
    assert decide(client, auth, "zhangsan", ap["id"], ap["version"]).status_code == 403  # applicant, can see
    assert decide(client, auth, "zhaoliu", ap["id"], ap["version"]).status_code == 404  # unrelated: invisible


def test_unrelated_user_gets_404_on_direct_access(client, auth):
    ap = first_pending(client, auth)
    assert client.get(f"/api/approvals/{ap['id']}", headers=auth("zhaoliu")).status_code == 404
    assert client.get(f"/api/approvals/{ap['id']}", headers=auth("zhangsan")).status_code == 200


def test_decision_success_then_terminal_conflict(client, auth, conn):
    ap = first_pending(client, auth)
    r = decide(client, auth, "lisi", ap["id"], ap["version"])
    assert r.status_code == 200 and r.json()["status"] == "approved" and r.json()["version"] == ap["version"] + 1
    r2 = decide(client, auth, "lisi", ap["id"], r.json()["version"], key="k2")
    assert r2.status_code == 409 and r2.json()["error"]["code"] == "conflict"
    hist = conn.execute("SELECT action FROM approval_history WHERE approval_id=? ORDER BY id", (ap["id"],)).fetchall()
    assert [h["action"] for h in hist] == ["create", "approve"]


def test_edit_bumps_version_and_stale_decision_conflicts(client, auth):
    ap = first_pending(client, auth)
    r = client.patch(f"/api/approvals/{ap['id']}", headers=auth("zhangsan"), json={"amount": 99999})
    assert r.status_code == 200 and r.json()["version"] == ap["version"] + 1
    stale = decide(client, auth, "lisi", ap["id"], ap["version"])
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "version_conflict"
    assert stale.json()["error"]["details"]["current_version"] == ap["version"] + 1


def test_idempotency_key_replays_first_result(client, auth, conn):
    ap = first_pending(client, auth)
    a = decide(client, auth, "lisi", ap["id"], ap["version"], key="same")
    b = decide(client, auth, "lisi", ap["id"], ap["version"], key="same")
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    n = conn.execute("SELECT COUNT(*) c FROM approval_history WHERE approval_id=? AND action='approve'", (ap["id"],))
    assert n.fetchone()["c"] == 1


def test_idempotency_key_required(client, auth):
    ap = first_pending(client, auth)
    r = client.post(f"/api/approvals/{ap['id']}/decision", headers=auth("lisi"),
                    json={"decision": "approve", "version": ap["version"]})
    assert r.status_code == 400


def test_withdraw_by_applicant_only(client, auth):
    ap = first_pending(client, auth)
    assert client.post(f"/api/approvals/{ap['id']}/withdraw", headers=auth("lisi")).status_code == 403
    r = client.post(f"/api/approvals/{ap['id']}/withdraw", headers=auth("zhangsan"))
    assert r.status_code == 200 and r.json()["status"] == "withdrawn"


def test_decision_ignores_self_reported_identity(client, auth):
    ap = first_pending(client, auth)
    r = client.post(f"/api/approvals/{ap['id']}/decision?uid=lisi&user_id=lisi",
                    headers={**auth("zhangsan"), "Idempotency-Key": "x", "X-User": "lisi"},
                    json={"decision": "approve", "version": ap["version"], "uid": "lisi"})
    assert r.status_code == 403


def test_failed_decision_leaves_no_history_or_event(client, auth, conn):
    ap = first_pending(client, auth)
    before = conn.execute("SELECT COUNT(*) c FROM event_outbox").fetchone()["c"]
    decide(client, auth, "lisi", ap["id"], ap["version"] + 5)  # version_conflict
    assert conn.execute("SELECT COUNT(*) c FROM event_outbox").fetchone()["c"] == before
    assert conn.execute("SELECT status FROM approvals WHERE id=?", (ap["id"],)).fetchone()["status"] == "pending"


def test_transaction_rolls_back_all_three_writes(conn, monkeypatch):
    p = users.principal_for_uid(conn, "lisi")
    ap = conn.execute("SELECT id,version FROM approvals WHERE approver_uid='lisi'").fetchone()
    monkeypatch.setattr(outbox, "enqueue", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        service.decide(conn, p, ap["id"], "approve", ap["version"], None, "k")
    row = conn.execute("SELECT status,version FROM approvals WHERE id=?", (ap["id"],)).fetchone()
    assert (row["status"], row["version"]) == ("pending", ap["version"])
    assert conn.execute("SELECT COUNT(*) c FROM approval_history WHERE action='approve'").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM idempotency_keys").fetchone()["c"] == 0


def test_pagination(client, auth):
    h = auth("lisi")
    page1 = client.get("/api/approvals?role=approver&limit=2", headers=h).json()
    assert len(page1["items"]) == 2 and page1["next_cursor"]
    page2 = client.get(f"/api/approvals?role=approver&limit=2&cursor={page1['next_cursor']}", headers=h).json()
    assert len(page2["items"]) == 1 and page2["next_cursor"] is None
