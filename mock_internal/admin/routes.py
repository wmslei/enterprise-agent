"""Server-rendered admin pages. Writes go through the same service layer as the API."""

import hmac
import json
from urllib.parse import quote

import aiosqlite
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from common.errors import ApiError
from mock_internal import db, users
from mock_internal.approvals import service as approvals
from mock_internal.auth.deps import get_conn
from mock_internal.auth.oauth import current_session
from mock_internal.docs.api import save_document, set_archived
from mock_internal.events import outbox

router = APIRouter(prefix="/admin")


class LoginRequired(Exception):
    def __init__(self, next_url: str):
        self.next_url = next_url


async def login_required_handler(_: Request, exc: LoginRequired):
    # admin pages are OA-only; log in at the OA login page (docs/10 §4.3)
    return RedirectResponse("/oa/login?next=" + quote(exc.next_url), status_code=303)


async def admin_session(request: Request, conn: aiosqlite.Connection = Depends(get_conn)):
    sess = await current_session(request, conn)
    if not sess:
        raise LoginRequired(request.url.path)
    if "admin" not in json.loads(sess["roles_json"]):
        raise ApiError(403, "forbidden", "admin role required")
    return sess


def _page(request: Request, name: str, sess, **ctx) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request, name, {"sess": sess, "csrf": sess["csrf"], **ctx}
    )


def _fail(request: Request, message: str) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, "error.html", {"message": message}, status_code=400)


async def _post(request: Request, sess, action, back: str):
    """Run a write action: CSRF check, ApiError -> error page, then redirect back."""
    form = await request.form()
    if not hmac.compare_digest(sess["csrf"], str(form.get("csrf", ""))):
        return _fail(request, "invalid csrf token")
    try:
        await action(form)
    except ApiError as e:
        return _fail(request, f"{e.code}: {e.message}")
    return RedirectResponse(back, status_code=303)


def _roles(form) -> list[str]:
    return [r for r in form.getlist("roles")]


@router.get("")
async def index():
    return RedirectResponse("/admin/users", status_code=303)


# --- users & departments ---------------------------------------------------


@router.get("/users")
async def users_page(request: Request, sess=Depends(admin_session), conn: aiosqlite.Connection = Depends(get_conn)):
    rows = await db.fetchall(
        conn, "SELECT u.*, d.name AS dept FROM users u JOIN departments d ON d.id=u.department_id ORDER BY u.uid"
    )
    depts = await db.fetchall(conn, "SELECT * FROM departments ORDER BY id")
    return _page(request, "users.html", sess, users=rows, depts=depts, roles=users.ROLES, loads=json.loads)


@router.post("/users")
async def user_create(request: Request, sess=Depends(admin_session), conn=Depends(get_conn)):
    async def act(f):
        await users.create_user(conn, f["uid"], f["name"], f["department_id"], f["password"], _roles(f) or None,
                                f.get("manager_uid") or None)

    return await _post(request, sess, act, "/admin/users")


@router.post("/users/{uid}")
async def user_update(uid: str, request: Request, sess=Depends(admin_session), conn=Depends(get_conn)):
    async def act(f):
        await users.update_user(conn, uid, name=f["name"], department_id=f["department_id"],
                                manager_uid=f.get("manager_uid") or None, roles=_roles(f) or ["employee"])

    return await _post(request, sess, act, "/admin/users")


@router.post("/users/{uid}/status")
async def user_status(uid: str, request: Request, sess=Depends(admin_session), conn=Depends(get_conn)):
    async def act(f):
        await users.set_status(conn, uid, f["status"])

    return await _post(request, sess, act, "/admin/users")


@router.post("/users/{uid}/password")
async def user_password(uid: str, request: Request, sess=Depends(admin_session), conn=Depends(get_conn)):
    async def act(f):
        await users.reset_password(conn, uid, f["password"])

    return await _post(request, sess, act, "/admin/users")


@router.get("/departments")
async def departments_page(request: Request, sess=Depends(admin_session),
                           conn: aiosqlite.Connection = Depends(get_conn)):
    depts = await db.fetchall(conn, "SELECT * FROM departments")
    return _page(request, "departments.html", sess, depts=depts)


@router.post("/departments")
async def department_create(request: Request, sess=Depends(admin_session), conn=Depends(get_conn)):
    async def act(f):
        await users.create_department(conn, f["name"])

    return await _post(request, sess, act, "/admin/departments")


# --- documents ---------------------------------------------------------------


@router.get("/documents")
async def documents_page(request: Request, sess=Depends(admin_session),
                         conn: aiosqlite.Connection = Depends(get_conn)):
    rows = await db.fetchall(conn, "SELECT * FROM documents ORDER BY updated_at DESC")
    return _page(request, "documents.html", sess, docs=rows)


@router.get("/documents/edit")
async def document_form(request: Request, id: str | None = None, sess=Depends(admin_session),
                        conn: aiosqlite.Connection = Depends(get_conn)):
    doc = await db.fetchone(conn, "SELECT * FROM documents WHERE doc_id=?", id) if id else None
    depts = await db.fetchall(conn, "SELECT * FROM departments")
    return _page(request, "document_edit.html", sess, doc=doc, depts=depts, roles=users.ROLES)


@router.post("/documents")
async def document_save(request: Request, sess=Depends(admin_session), conn=Depends(get_conn)):
    async def act(f):
        await save_document(conn, doc_id=f.get("doc_id") or None, title=f["title"], content=f["content"],
                            visibility=f["visibility"], department_id=f.get("department_id"), role=f.get("role"),
                            owner_uid=f.get("owner_uid"))

    return await _post(request, sess, act, "/admin/documents")


@router.post("/documents/{doc_id}/archive")
async def document_archive(doc_id: str, request: Request, sess=Depends(admin_session),
                           conn: aiosqlite.Connection = Depends(get_conn)):
    async def act(f):
        await set_archived(conn, doc_id, f["archived"] == "1")

    return await _post(request, sess, act, "/admin/documents")


# --- approvals -----------------------------------------------------------------


@router.get("/approvals")
async def approvals_page(request: Request, sess=Depends(admin_session),
                         conn: aiosqlite.Connection = Depends(get_conn)):
    rows = await db.fetchall(conn, "SELECT * FROM approvals ORDER BY seq DESC LIMIT 100")
    us = await db.fetchall(conn, "SELECT uid,name FROM users WHERE status='active' ORDER BY uid")
    return _page(request, "approvals.html", sess, approvals=rows, users=us, types=approvals.TYPES)


@router.post("/approvals")
async def approval_submit(request: Request, sess=Depends(admin_session), conn=Depends(get_conn)):
    async def act(f):
        amount = float(f["amount"]) if f.get("amount") else None
        await approvals.create(conn, await users.principal_for_uid(conn, f["as_uid"]), f["type"], f["title"],
                               f.get("reason", ""), amount)

    return await _post(request, sess, act, "/admin/approvals")


@router.get("/approvals/{approval_id}")
async def approval_detail(approval_id: str, request: Request, sess=Depends(admin_session),
                          conn: aiosqlite.Connection = Depends(get_conn)):
    row = await db.fetchone(conn, "SELECT applicant_uid FROM approvals WHERE id=?", approval_id)
    if not row:
        raise ApiError(404, "not_found", "approval not found")
    detail = await approvals.get(conn, await users.principal_for_uid(conn, row["applicant_uid"]), approval_id)
    return _page(request, "approval_detail.html", sess, a=detail)


@router.post("/approvals/{approval_id}/edit")
async def approval_edit(approval_id: str, request: Request, sess=Depends(admin_session),
                        conn: aiosqlite.Connection = Depends(get_conn)):
    async def act(f):
        amount = float(f["amount"]) if f.get("amount") else None
        await approvals.edit(conn, await users.principal_for_uid(conn, f["as_uid"]), approval_id,
                             title=f.get("title") or None, reason=f.get("reason"), amount=amount)

    return await _post(request, sess, act, f"/admin/approvals/{approval_id}")


@router.post("/approvals/{approval_id}/withdraw")
async def approval_withdraw(approval_id: str, request: Request, sess=Depends(admin_session),
                            conn: aiosqlite.Connection = Depends(get_conn)):
    async def act(f):
        await approvals.withdraw(conn, await users.principal_for_uid(conn, f["as_uid"]), approval_id)

    return await _post(request, sess, act, f"/admin/approvals/{approval_id}")


# --- events --------------------------------------------------------------------


@router.get("/events")
async def events_page(request: Request, sess=Depends(admin_session), conn: aiosqlite.Connection = Depends(get_conn)):
    rows = await db.fetchall(conn, "SELECT * FROM event_outbox ORDER BY created_at DESC LIMIT 200")
    return _page(request, "events.html", sess, events=rows)


@router.post("/events/{event_id}/resend")
async def event_resend(event_id: str, request: Request, sess=Depends(admin_session),
                       conn: aiosqlite.Connection = Depends(get_conn)):
    async def act(f):
        await outbox.resend_dead(conn, event_id)

    return await _post(request, sess, act, "/admin/events")