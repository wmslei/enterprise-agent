"""Task API: POST /api/tasks (submit), GET /api/tasks/{id} (status).

Mounted under /oa like the rest of the OA business API; the control-plane job
router is the only caller (docs/12 §7).
"""

from typing import Any

import aiosqlite
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from mock_internal.auth.deps import Principal, get_conn, principal_dep
from mock_internal.tasks import service

router = APIRouter(prefix="/api/tasks")
use = principal_dep("tasks", system="oa")


class CreateBody(BaseModel):
    kind: str = Field(min_length=1, max_length=64)
    args: dict[str, Any] = Field(default_factory=dict)


@router.post("", status_code=201)
async def create(body: CreateBody, p: Principal = Depends(use), conn: aiosqlite.Connection = Depends(get_conn)):
    return await service.create(conn, p, body.kind, body.args)


@router.get("/{task_id}")
async def get(task_id: str, p: Principal = Depends(use), conn: aiosqlite.Connection = Depends(get_conn)):
    return await service.get(conn, p, task_id)