"""HR system tools (docs/10 §8): read-only employee queries over /hr/employees."""

from pydantic import Field

from control_plane.mcp_server.tools.base import CallRequest, NoArgs, Tool
from control_plane.systems import SYSTEM_HR


class SearchEmployeesArgs(NoArgs):
    query: str = Field(min_length=1, max_length=200, description="按姓名、部门或工号搜索")
    top_k: int = Field(5, ge=1, le=20, description="返回条数上限")


async def get_employee_info(hub, user, req: CallRequest) -> dict:
    """The caller's own HR record (position, hire date, department)."""
    external = await hub.identity.external_uid(user.agent_user_id, SYSTEM_HR)
    if not external:
        return {"error": "尚未绑定 HR 系统账号"}
    return await hub.systems.for_user(user.agent_user_id, SYSTEM_HR).get_employee(external)


async def search_employees(hub, user, req: CallRequest) -> dict:
    return await hub.systems.for_user(user.agent_user_id, SYSTEM_HR).search_employees(
        req.args.query, req.args.top_k)


TOOLS: list[Tool] = [
    Tool("get_employee_info", "查询我本人的 HR 信息（职务、入职日期、部门）", NoArgs, "read", SYSTEM_HR,
         get_employee_info),
    Tool("search_employees", "按姓名/部门/工号搜索同事，返回 uid、姓名、部门、职务",
         SearchEmployeesArgs, "read", SYSTEM_HR, search_employees),
]
