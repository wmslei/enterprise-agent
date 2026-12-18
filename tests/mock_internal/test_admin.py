import re

from fastapi.testclient import TestClient


def browser(app, uid, password="ChangeMe123!"):
    c = TestClient(app, follow_redirects=False)
    c.post("/login", data={"username": uid, "password": password, "next": "/admin"})
    return c


def csrf_of(c, path="/admin/users"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)


def test_non_admin_is_rejected(app):
    assert browser(app, "zhangsan").get("/admin/users").status_code == 403


def test_anonymous_is_redirected_to_login(app):
    r = TestClient(app, follow_redirects=False).get("/admin/users")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_admin_creates_user_dept_doc_and_approval_visible_via_api(app, client, auth):
    c = browser(app, "admin")
    t = csrf_of(c)
    assert c.post("/admin/departments", data={"csrf": t, "name": "市场部"}).status_code == 303
    dept = [d for d in re.findall(r'value="(dept_[0-9a-f]+)"', c.get("/admin/users").text)][0]
    r = c.post("/admin/users", data={"csrf": t, "uid": "sunba", "name": "孙八", "department_id": dept,
               "manager_uid": "lisi", "password": "ChangeMe123!", "roles": "employee"})
    assert r.status_code == 303
    r = c.post("/admin/documents", data={"csrf": t, "title": "市场活动指南", "content": "线下活动须提前报备",
               "visibility": "all"})
    assert r.status_code == 303
    r = c.post("/admin/approvals", data={"csrf": t, "as_uid": "sunba", "type": "expense", "title": "活动费用",
               "amount": "100", "reason": "x"})
    assert r.status_code == 303

    sun = TestClient(app)
    items = client.get("/api/approvals?role=approver", headers=auth("lisi")).json()["items"]
    assert any(i["applicant_uid"] == "sunba" for i in items)
    assert sun is not None
    assert any(r["title"] == "市场活动指南" for r in client.post(
        "/api/docs/search", headers=auth("wangwu"), json={"query": "活动"}).json()["results"])


def test_admin_post_requires_csrf(app):
    c = browser(app, "admin")
    r = c.post("/admin/departments", data={"csrf": "bad", "name": "X"})
    assert r.status_code == 400


def test_admin_disable_user_emits_event_and_revokes(app, client, auth, conn):
    h = auth("zhangsan")
    c = browser(app, "admin")
    c.post("/admin/users/zhangsan/status", data={"csrf": csrf_of(c), "status": "disabled"})
    assert client.get("/api/me", headers=h).status_code == 401
    assert conn.execute("SELECT COUNT(*) FROM event_outbox WHERE type='user.disabled'").fetchone()[0] == 1


def test_admin_html_escapes_untrusted_content(app, conn):
    conn.execute("UPDATE approvals SET title='<script>alert(1)</script>' WHERE seq=1")
    c = browser(app, "admin")
    assert "<script>alert(1)</script>" not in c.get("/admin/approvals").text
