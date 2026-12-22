"""HR system API (docs/10 §4.2): employee search + employee profile.

Mounted at /hr. Read-only scopes (employees:read); no approvals/docs here.
"""

from typing import Annotated

import aiosqlite
from fastapi import APIRouter, Depends, Query

from common.errors import ApiError
from mock_internal import db
from mock_internal.auth.deps import Principal, get_conn, principal_dep

_USER_SELECT = (
    "SELECT u.uid,u.name,d.name AS department,u.emp_no,u.status,"
    " COALESCE(hp.position,'') AS position, COALESCE(hp.hire_date,'') AS hire_date "
    "FROM users u JOIN departments d ON d.id=u.department_id "
    "LEFT JOIN hr_profiles hp ON hp.emp_no=u.emp_no "
)


def build_router(system: str) -> APIRouter:
    r = APIRouter()

    @r.get("/employees")
    async def search_employees(
        p: Principal = Depends(principal_dep("employees:read", system=system)),
        conn: aiosqlite.Connection = Depends(get_conn),
        query: str = Query("", description="姓名/部门/工号 模糊匹配"),
        top_k: Annotated[int, Query(ge=1, le=20)] = 5,
    ):
        rows = await db.fetchall(
            conn,
            _USER_SELECT
            + "WHERE u.system=? AND (u.name LIKE ? OR d.name LIKE ? OR u.emp_no LIKE ?) "
            "ORDER BY u.uid LIMIT ?",
            (system, f"%{query}%", f"%{query}%", f"%{query}%", top_k),
        )
        return {"items": [dict(row) for row in rows]}

    @r.get("/employees/{uid}")
    async def get_employee(
        p: Principal = Depends(principal_dep("employees:read", system=system)),
        conn: aiosqlite.Connection = Depends(get_conn),
        uid: str = "",
    ):
        row = await db.fetchone(conn, _USER_SELECT + "WHERE u.system=? AND u.uid=?", (system, uid))
        if not row:
            raise ApiError(404, "not_found", "employee not found")
        return dict(row)

    return r
