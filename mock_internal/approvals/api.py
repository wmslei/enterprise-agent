from typing import Literal

import aiosqlite
from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, Field

from common.errors import ApiError
from mock_internal.approvals import service
from mock_internal.auth.deps import Principal, get_conn, principal_dep

router = APIRouter(prefix="/api/approvals")

read = principal_dep("approvals:read", system="oa")
write = principal_dep("approvals:write", system="oa")


class CreateBody(BaseModel):
    type: Literal["purchase", "expense", "leave"]
    title: str = Field(min_length=1, max_length=200)
    reason: str = Field("", max_length=2000)
    amount: float | None = Field(None, ge=0)


class EditBody(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=200)
    reason: str | None = Field(None, max_length=2000)
    amount: float | None = Field(None, ge=0)


class DecisionBody(BaseModel):
    decision: Literal["approve", "reject"]
    version: int = Field(ge=1)
    comment: str | None = Field(None, max_length=1000)


@router.get("")
async def list_approvals(
    role: str = "approver",
    status: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    cursor: int | None = None,
    p: Principal = Depends(read),
    conn: aiosqlite.Connection = Depends(get_conn),
):
    return await service.list_(conn, p, role, status, limit, cursor)


@router.post("", status_code=201)
async def create(
    body: CreateBody, p: Principal = Depends(write), conn: aiosqlite.Connection = Depends(get_conn)
):
    return await service.create(conn, p, body.type, body.title, body.reason, body.amount)


@router.get("/{approval_id}")
async def get(
    approval_id: str, p: Principal = Depends(read), conn: aiosqlite.Connection = Depends(get_conn)
):
    return await service.get(conn, p, approval_id)


@router.patch("/{approval_id}")
async def edit(
    approval_id: str, body: EditBody, p: Principal = Depends(write),
    conn: aiosqlite.Connection = Depends(get_conn),
):
    return await service.edit(conn, p, approval_id, title=body.title, reason=body.reason, amount=body.amount)


@router.post("/{approval_id}/withdraw")
async def withdraw(
    approval_id: str, p: Principal = Depends(write), conn: aiosqlite.Connection = Depends(get_conn)
):
    return await service.withdraw(conn, p, approval_id)


@router.post("/{approval_id}/decision")
async def decision(
    approval_id: str,
    body: DecisionBody,
    idempotency_key: str | None = Header(None),
    p: Principal = Depends(write),
    conn: aiosqlite.Connection = Depends(get_conn),
):
    if not idempotency_key:
        raise ApiError(400, "bad_request", "Idempotency-Key header is required")
    return await service.decide(conn, p, approval_id, body.decision, body.version, body.comment, idempotency_key)