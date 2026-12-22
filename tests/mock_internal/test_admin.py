import re

import httpx
import pytest

from mock_internal import db

pytestmark = pytest.mark.anyio


async def browser(app, uid, password="ChangeMe123!"):
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mi")
    await c.post("/oa/login", data={"username": uid, "password": password, "next": "/admin"})
    return c


async def csrf_of(c, path="/admin/users"):
    return re.search(r'name="csrf" value="([^"]+)"', (await c.get(path)).text).group(1)


async def test_non_admin_is_rejected(app):
    c = await browser(app, "zhangsan")
    assert (await c.get("/admin/users")).status_code == 403
    await c.aclose()


async def test_anonymous_is_redirected_to_login(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mi") as c:
        r = await c.get("/admin/users")
    assert r.status_code == 303 and r.headers["location"].startswith("/oa/login")


async def test_admin_creates_user_dept_doc_and_approval_visible_via_api(app, client, auth):
    c = await browser(app, "admin")
    t = await csrf_of(c)
    assert (await c.post("/admin/departments", data={"csrf": t, "name": "市场部"})).status_code == 303
    dept = [d for d in re.findall(r'value="(dept_[0-9a-f]+)"', (await c.get("/admin/users")).text)][0]
    r = await c.post("/admin/users", data={"csrf": t, "uid": "sunba", "name": "孙八", "department_id": dept,
               "manager_uid": "lisi", "password": "ChangeMe123!", "roles": "employee"})
    assert r.status_code == 303
    r = await c.post("/admin/documents", data={"csrf": t, "title": "市场活动指南", "content": "线下活动须提前报备",
               "visibility": "all"})
    assert r.status_code == 303
    r = await c.post("/admin/approvals", data={"csrf": t, "as_uid": "sunba", "type": "expense", "title": "活动费用",
               "amount": "100", "reason": "x"})
    assert r.status_code == 303

    items = (await client.get("/oa/api/approvals?role=approver", headers=await auth("lisi"))).json()["items"]
    assert any(i["applicant_uid"] == "sunba" for i in items)
    assert any(r["title"] == "市场活动指南" for r in (await client.post(
        "/oa/api/docs/search", headers=await auth("wangwu"), json={"query": "活动"})).json()["results"])
    await c.aclose()


async def test_admin_post_requires_csrf(app):
    c = await browser(app, "admin")
    r = await c.post("/admin/departments", data={"csrf": "bad", "name": "X"})
    assert r.status_code == 400
    await c.aclose()


async def test_admin_disable_user_emits_event_and_revokes(app, client, auth, conn):
    h = await auth("zhangsan")
    c = await browser(app, "admin")
    await c.post("/admin/users/zhangsan/status", data={"csrf": await csrf_of(c), "status": "disabled"})
    assert (await client.get("/oa/api/me", headers=h)).status_code == 401
    row = await db.fetchone(conn, "SELECT COUNT(*) n FROM event_outbox WHERE type='user.disabled'")
    assert row["n"] == 1
    await c.aclose()


async def test_admin_html_escapes_untrusted_content(app, conn):
    await db.run(conn, "UPDATE approvals SET title='<script>alert(1)</script>' WHERE seq=1")
    c = await browser(app, "admin")
    assert "<script>alert(1)</script>" not in (await c.get("/admin/approvals")).text
    await c.aclose()