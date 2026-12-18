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
    decision: Literal["approve", "reject"] | None = Field(
        None, description="用户已明确表态时填写；未表态时留空，卡片将同时提供同意/拒绝按钮")
    comment: str | None = Field(None, max_length=500, description="可选备注，仅作为卡片上的不可信文本展示")


class SubmitArgs(BaseModel):
    type: Literal["purchase", "expense", "leave"] = Field(description="申请类型：采购/报销/请假")
    title: str = Field(min_length=1, max_length=200, description="申请标题")
    reason: str = Field("", max_length=2000, description="申请原因")
    amount: float | None = Field(None, ge=0, description="金额，请假等无金额申请留空")


class ListMyApprovalsArgs(BaseModel):
    status: Literal["pending", "approved", "rejected", "withdrawn"] | None = Field(
        None, description="按状态过滤；不填返回全部状态")


class UpdateApprovalArgs(BaseModel):
    approval_id: str = Field(min_length=1, max_length=64)
    title: str | None = Field(None, min_length=1, max_length=200, description="新标题")
    reason: str | None = Field(None, max_length=2000, description="新原因")
    amount: float | None = Field(None, ge=0, description="新金额")


class WithdrawApprovalArgs(BaseModel):
    approval_id: str = Field(min_length=1, max_length=64)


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
    actions = [a.decision, "cancel"] if a.decision else ["approve", "reject", "cancel"]
    await wf.issue_card(ctx.core, ctx.agent_user_id, approval, actions, f"run:{ctx.run_id}",
                        context=ctx.context, comment=a.comment)
    return {"ok": True, "message": "已发送确认卡片，等待用户确认。在用户点击之前审批不会生效。"}


async def submit_approval(ctx: ToolContext, a: SubmitArgs) -> dict:
    """Creates a real approval on behalf of the user; the applicant is their own explicit intent."""
    r = await ctx.internal.create_approval(a.type, a.title, a.reason, a.amount)
    return {"ok": True, "approval_id": r["id"], "status": r["status"],
            "message": "申请已提交，审批人会收到确认卡片。"}


async def list_my_approvals(ctx: ToolContext, a: ListMyApprovalsArgs) -> dict:
    return await ctx.internal.list_approvals("applicant", a.status)


async def update_approval(ctx: ToolContext, a: UpdateApprovalArgs) -> dict:
    if a.title is None and a.reason is None and a.amount is None:
        return {"error": "至少要提供一个要修改的字段（标题/原因/金额）"}
    r = await ctx.internal.update_approval(a.approval_id, title=a.title, reason=a.reason,
                                           amount=a.amount)
    return {"ok": True, "approval_id": r["id"], "version": r["version"], "status": r["status"]}


async def withdraw_approval(ctx: ToolContext, a: WithdrawApprovalArgs) -> dict:
    r = await ctx.internal.withdraw_approval(a.approval_id)
    return {"ok": True, "approval_id": r["id"], "status": r["status"],
            "message": "申请已撤回，不可恢复。"}


def build_registry() -> Registry:
    return Registry([
        Tool("search_docs", "在企业文档库中检索（已按当前用户权限过滤）", SearchDocsArgs, "read", search_docs),
        Tool("get_doc", "读取一篇文档全文", GetDocArgs, "read", get_doc),
        Tool("list_pending_approvals", "列出我作为审批人的待办审批", NoArgs, "read", list_pending_approvals),
        Tool("get_approval", "查看审批单详情", GetApprovalArgs, "read", get_approval),
        Tool("propose_approval_decision",
             "对某审批单发起确认卡片。用户已明确同意/拒绝时填 decision；未表态时 decision 留空，"
             "由用户在卡片上自行点击。只会发送确认卡片，不会直接执行，也不要用文本追问用户同意还是拒绝。",
             ProposeArgs, "propose",
             propose_approval_decision),
        Tool("submit_approval",
             "代表用户提交一条新的审批申请（采购/报销/请假），提交后申请进入待审批状态。"
             "调用前必须先在文本中向用户复述类型、标题、原因、金额，并获得用户明确确认；"
             "未确认不得调用。字段缺失时先向用户询问，不要编造。",
             SubmitArgs, "write", submit_approval),
        Tool("list_my_approvals", "列出我提交的审批申请（默认全部状态，可按状态过滤）",
             ListMyApprovalsArgs, "read", list_my_approvals),
        Tool("update_approval",
             "修改我提交的、仍在待审批状态的申请（标题/原因/金额，至少填一项）。"
             "调用前先用 get_approval 核对当前内容和状态，用文本向用户复述将改成的内容，"
             "获得明确确认后才调用。",
             UpdateApprovalArgs, "write", update_approval),
        Tool("withdraw_approval",
             "撤回我提交的、仍在待审批状态的申请。撤回是不可逆操作：先用 get_approval 确认单号"
             "和状态，用文本告知用户撤回后不可恢复，获得明确确认后才调用。",
             WithdrawApprovalArgs, "write", withdraw_approval),
    ])


def args_hash(args: dict) -> str:
    return hashlib.sha256(json.dumps(args, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]
