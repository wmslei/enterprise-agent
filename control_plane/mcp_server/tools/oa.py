"""The 9 OA tools (docs/08 §5.3, docs/10 §8.1). Migrated verbatim from the
pre-split agent_core/tools/builtin.py: names, descriptions (including the
business rules — they travel with the tools per docs/05 §3.2) and argument
schemas are unchanged. Handlers take a ResolvedUser; tokens never appear in
results (SystemHandler injects them at the HTTP layer)."""

from typing import Literal

from pydantic import BaseModel, Field

from control_plane.approvals import service as wf
from control_plane.mcp_server.tools.base import CallRequest, NoArgs, Tool
from control_plane.systems import SYSTEM_OA


# --- argument models (migrated verbatim) ---------------------------------------

class SearchDocsArgs(BaseModel):
    query: str = Field(min_length=1, max_length=500, description="搜索关键词或问题")
    top_k: int = Field(5, ge=1, le=5)


class GetDocArgs(BaseModel):
    doc_id: str = Field(min_length=1, max_length=64)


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


# --- handlers -------------------------------------------------------------------

async def search_docs(hub, user, req: CallRequest) -> dict:
    return await hub.systems.for_user(user.agent_user_id, SYSTEM_OA).search_docs(req.args.query, req.args.top_k)


async def get_doc(hub, user, req: CallRequest) -> dict:
    return await hub.systems.for_user(user.agent_user_id, SYSTEM_OA).get_doc(req.args.doc_id)


async def list_pending_approvals(hub, user, req: CallRequest) -> dict:
    return await hub.systems.for_user(user.agent_user_id, SYSTEM_OA).list_approvals("approver", "pending")


async def get_approval(hub, user, req: CallRequest) -> dict:
    return await hub.systems.for_user(user.agent_user_id, SYSTEM_OA).get_approval(req.args.approval_id)


async def propose_approval_decision(hub, user, req: CallRequest) -> dict:
    """Never executes. Re-fetches the approval and queues a confirm card built from that data."""
    a: ProposeArgs = req.args
    api = hub.systems.for_user(user.agent_user_id, SYSTEM_OA)
    approval = await api.get_approval(a.approval_id)
    if approval.get("approver_uid") != await hub.identity.external_uid(user.agent_user_id, SYSTEM_OA):
        return {"error": "你不是该申请的审批人"}
    if approval["status"] != "pending":
        return {"error": f"该申请当前状态为 {approval['status']}，不能审批"}
    if await hub.identity.status(user.agent_user_id) != "active":
        return {"error": "账号不可用"}
    actions = [a.decision, "cancel"] if a.decision else ["approve", "reject", "cancel"]
    await wf.issue_card(hub, user.agent_user_id, approval, actions, f"run:{req.run_id}",
                        context=req.context, comment=a.comment)
    return {"ok": True, "message": "已发送确认卡片，等待用户确认。在用户点击之前审批不会生效。"
                                   "卡片已包含单据的全部信息，最终回复只需一句简短说明（如\"卡片已发出，请在卡片上确认\"），不要复述卡片内容。"}


async def submit_approval(hub, user, req: CallRequest) -> dict:
    """Creates a real approval on behalf of the user; the applicant is their own explicit intent."""
    a: SubmitArgs = req.args
    r = await hub.systems.for_user(user.agent_user_id, SYSTEM_OA).create_approval(a.type, a.title, a.reason, a.amount)
    return {"ok": True, "approval_id": r["id"], "status": r["status"],
            "message": "申请已提交，审批人会收到确认卡片。"}


async def list_my_approvals(hub, user, req: CallRequest) -> dict:
    return await hub.systems.for_user(user.agent_user_id, SYSTEM_OA).list_approvals("applicant", req.args.status)


async def update_approval(hub, user, req: CallRequest) -> dict:
    a: UpdateApprovalArgs = req.args
    if a.title is None and a.reason is None and a.amount is None:
        return {"error": "至少要提供一个要修改的字段（标题/原因/金额）"}
    r = await hub.systems.for_user(user.agent_user_id, SYSTEM_OA).update_approval(
        a.approval_id, title=a.title, reason=a.reason, amount=a.amount)
    return {"ok": True, "approval_id": r["id"], "version": r["version"], "status": r["status"]}


async def withdraw_approval(hub, user, req: CallRequest) -> dict:
    r = await hub.systems.for_user(user.agent_user_id, SYSTEM_OA).withdraw_approval(req.args.approval_id)
    return {"ok": True, "approval_id": r["id"], "status": r["status"],
            "message": "申请已撤回，不可恢复。"}


# --- registry --------------------------------------------------------------------

TOOLS: list[Tool] = [
    Tool("search_docs", "在企业文档库中检索（已按当前用户权限过滤）", SearchDocsArgs, "read", SYSTEM_OA, search_docs),
    Tool("get_doc", "读取一篇文档全文", GetDocArgs, "read", SYSTEM_OA, get_doc),
    Tool("list_pending_approvals", "列出我作为审批人的待办审批", NoArgs, "read", SYSTEM_OA, list_pending_approvals),
    Tool("get_approval", "查看审批单详情", GetApprovalArgs, "read", SYSTEM_OA, get_approval),
    Tool("propose_approval_decision",
         "对某审批单发起确认卡片。用户已明确同意/拒绝时填 decision；未表态时 decision 留空，"
         "由用户在卡片上自行点击。只会发送确认卡片，不会直接执行，也不要用文本追问用户同意还是拒绝。"
         "发卡成功后的最终回复只写一句简短说明，不要复述卡片里的内容。",
         ProposeArgs, "propose", SYSTEM_OA,
         propose_approval_decision),
    Tool("submit_approval",
         "代表用户提交一条新的审批申请（采购/报销/请假），提交后申请进入待审批状态。"
         "调用前必须先在文本中向用户复述类型、标题、原因、金额，并获得用户明确确认；"
         "未确认不得调用。字段缺失时先向用户询问，不要编造。",
         SubmitArgs, "write", SYSTEM_OA, submit_approval),
    Tool("list_my_approvals", "列出我提交的审批申请（默认全部状态，可按状态过滤）",
         ListMyApprovalsArgs, "read", SYSTEM_OA, list_my_approvals),
    Tool("update_approval",
         "修改我提交的、仍在待审批状态的申请（标题/原因/金额，至少填一项）。"
         "调用前先用 get_approval 核对当前内容和状态，用文本向用户复述将改成的内容，"
         "获得明确确认后才调用。",
         UpdateApprovalArgs, "write", SYSTEM_OA, update_approval),
    Tool("withdraw_approval",
         "撤回我提交的、仍在待审批状态的申请。撤回是不可逆操作：先用 get_approval 确认单号"
         "和状态，用文本告知用户撤回后不可恢复，获得明确确认后才调用。",
         WithdrawApprovalArgs, "write", SYSTEM_OA, withdraw_approval),
]
