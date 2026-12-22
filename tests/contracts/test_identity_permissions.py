"""docs/00 §9 「身份与权限」: token-only identity, cross-user isolation,
RAG permission filtering, revoked/disabled tokens, version conflicts."""
import re

from tests.contracts.helpers import api, internal_token, read_rows


def _create(services, token, title, **extra):
    body = {"type": "purchase", "title": title, "reason": "r", "amount": 42, **extra}
    r = api(services.internal_url, token, "POST", "/oa/api/approvals", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_self_reported_identity_is_ignored(services):
    """A body claiming another user's identity changes nothing; the token wins."""
    tok = internal_token(services, "zhangsan")
    ap = _create(services, tok, "自报身份采购单", applicant_uid="lisi", uid="lisi",
                 approver_uid="admin")
    assert ap["applicant_uid"] == "zhangsan"
    assert ap["approver_uid"] == "lisi"  # manager, not the claimed "admin"


def test_cross_user_approval_access_is_404(services):
    tok_zs = internal_token(services, "zhangsan")
    ap = _create(services, tok_zs, "跨用户访问采购单")
    aid = ap["id"]

    tok_zl = internal_token(services, "zhaoliu")  # neither applicant nor approver
    assert api(services.internal_url, tok_zl, "GET", f"/oa/api/approvals/{aid}").status_code == 404
    r = api(services.internal_url, tok_zl, "POST", f"/oa/api/approvals/{aid}/decision",
            json={"decision": "approve", "version": 1},
            headers={"Idempotency-Key": "idem-cross-1"})
    assert r.status_code == 404


def test_rag_results_respect_token_permissions(services):
    tok_zs = internal_token(services, "zhangsan")   # procurement dept, no finance role
    r = api(services.internal_url, tok_zs, "POST", "/oa/api/docs/search",
            json={"query": "预算", "top_k": 10})
    assert r.status_code == 200
    assert all(hit["doc_id"] != "doc_budget" for hit in r.json()["results"])

    tok_zl = internal_token(services, "zhaoliu")    # finance role
    r = api(services.internal_url, tok_zl, "POST", "/oa/api/docs/search",
            json={"query": "预算", "top_k": 10})
    assert r.status_code == 200
    assert any(hit["doc_id"] == "doc_budget" for hit in r.json()["results"])


def test_revoked_token_returns_401(services):
    tok = internal_token(services, "lisi")
    assert api(services.internal_url, tok, "GET", "/oa/api/me").status_code == 200
    cfg = services.hub.systems["oa"]
    r = httpx_post_form(services, "/oa/oauth/revoke",
                        {"token": tok, "client_id": cfg.client_id, "client_secret": cfg.client_secret})
    assert r.status_code == 200, r.text
    assert api(services.internal_url, tok, "GET", "/oa/api/me").status_code == 401


def test_disabled_user_token_rejected_immediately(services):
    tok = internal_token(services, "zhaoliu")
    assert api(services.internal_url, tok, "GET", "/oa/api/me").status_code == 200

    admin = _admin_client(services)
    page = admin.get(f"{services.internal_url}/admin/users")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = admin.post(f"{services.internal_url}/admin/users/zhaoliu/status",
                   data={"csrf": csrf, "status": "disabled"})
    assert r.status_code == 303, r.text

    assert api(services.internal_url, tok, "GET", "/oa/api/me").status_code == 401


def test_stale_version_decision_conflicts(services):
    tok_zs = internal_token(services, "zhangsan")
    ap = _create(services, tok_zs, "版本冲突采购单")
    tok_lisi = internal_token(services, "lisi")
    r = api(services.internal_url, tok_lisi, "POST", f"/oa/api/approvals/{ap['id']}/decision",
            json={"decision": "approve", "version": 99},
            headers={"Idempotency-Key": "idem-conflict-1"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "version_conflict"
    # the approval is still pending for the correct version
    row = read_rows(f"{services.tmpdir}/internal.db",
                    "SELECT status, version FROM approvals WHERE id=?", (ap["id"],))[0]
    assert row["status"] == "pending" and row["version"] == 1


# --- local helpers -----------------------------------------------------------------

def httpx_post_form(services, path, data):
    import httpx
    return httpx.post(f"{services.internal_url}{path}", data=data, timeout=10)


def _admin_client(services):
    from tests.e2e.helpers import admin_login
    return admin_login(services.internal_url)