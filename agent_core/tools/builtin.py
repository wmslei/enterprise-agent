import hashlib
import json
from typing import Literal

from pydantic import BaseModel, Field

from agent_core.errors import InternalError
from agent_core.handlers import approvals as wf
from agent_core.tools.registry import Registry, Tool, ToolContext


class SearchDocsArgs(BaseModel):
    query: str = Field(min_length=1, max_length=500, description="搜索关键词或问题")
    top_k: int = Field(5, ge=1, le=5)


class GetDocArgs(BaseModel):
    doc_id: str = Field(min_length=1, max_length=64)


class NoArgs(BaseModel):
    pass


class GetApprovalArgs(BaseModel):
    approval_id: str = Field(min_length=1, max_length=64)


class ProposeArgs(BaseModel):
    approval_id: str = Field(min_length=1, max_length=64)
    decision: Literal["approve", "reject"]
    comment: str | None = Field(None, max_length=500, description="可选备注，仅作为卡片上的不可信文本展示")


def _denied(e: InternalError) -> dict:
    if e.status in (403, 404):
        return {"error": "没有权限或不存在"}
    return {"error": f"内部系统返回错误：{e.code}"}


async def search_docs(ctx: ToolContext, a: SearchDocsArgs) -> dict:
    return await ctx.internal.search_docs(a.query, a.top_k)


async def get_doc(ctx: ToolContext, a: GetDocArgs) -> dict:
    return await ctx.internal.get_doc(a.doc_id)


async def list_pending_approvals(ctx: ToolContext, a: NoArgs) -> dict:
    return await ctx.internal.list_approvals("approver", "pending")


async def get_approval(ctx: ToolContext, a: GetApprovalArgs) -> dict:
    return await ctx.internal.get_approval(a.approval_id)


async def propose_approval_decision(ctx: ToolContext, a: ProposeArgs) -> dict:
    """Never executes. Re-fetches the approval and queues a confirm card built from that data."""
    approval = await ctx.internal.get_approval(a.approval_id)
    if approval.get("approver_uid") != await ctx.core.identity.external_uid(ctx.agent_user_id):
        return {"error": "你不是该申请的审批人"}
    if approval["status"] != "pending":
        return {"error": f"该申请当前状态为 {approval['status']}，不能审批"}
    if await ctx.core.identity.status(ctx.agent_user_id) != "active":
        return {"error": "账号不可用"}
    await wf.issue_card(ctx.core, ctx.agent_user_id, approval, [a.decision, "cancel"], f"run:{ctx.run_id}",
                        context=ctx.context, comment=a.comment)
    return {"ok": True, "message": "已发送确认卡片，等待用户确认。在用户点击之前审批不会生效。"}


def build_registry() -> Registry:
    return Registry([
        Tool("search_docs", "在企业文档库中检索（已按当前用户权限过滤）", SearchDocsArgs, "read", search_docs),
        Tool("get_doc", "读取一篇文档全文", GetDocArgs, "read", get_doc),
        Tool("list_pending_approvals", "列出我作为审批人的待办审批", NoArgs, "read", list_pending_approvals),
        Tool("get_approval", "查看审批单详情", GetApprovalArgs, "read", get_approval),
        Tool("propose_approval_decision",
             "提出审批意见（同意/拒绝）。只会向用户发送确认卡片，不会直接执行。", ProposeArgs, "propose",
             propose_approval_decision),
    ])


def args_hash(args: dict) -> str:
    return hashlib.sha256(json.dumps(args, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]
