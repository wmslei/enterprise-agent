"""Tool registry aggregation (docs/10 §8.1): one module per system.

Since docs/14 T2 the runtime tool surface is tenant config (control_plane/
tenants.py, DB-backed); these built-in definitions serve as the seed for the
'default' tenant and as the code-plugin library: orchestrating tools are
referenced by handler name through PLUGINS.
"""

from control_plane.mcp_server.tools import hr as _hr
from control_plane.mcp_server.tools import oa as _oa
from control_plane.mcp_server.tools.base import CallRequest, Handler, NoArgs, Tool, _denied
from control_plane.mcp_server.tools.hr import TOOLS as HR_TOOLS
from control_plane.mcp_server.tools.oa import TOOLS as OA_TOOLS

__all__ = ["CallRequest", "NoArgs", "PLUGINS", "Tool", "_denied", "build_tools"]


def build_tools() -> list[Tool]:
    return [*OA_TOOLS, *HR_TOOLS]


# Code-plugin library (docs/14 decision 2): tenant configs reference these by
# name. Thin forwarding tools may instead declare an endpoint template; the
# handlers below remain available for tenants that prefer the code path.
PLUGINS: dict[str, Handler] = {
    "search_docs": _oa.search_docs,
    "get_doc": _oa.get_doc,
    "list_pending_approvals": _oa.list_pending_approvals,
    "get_approval": _oa.get_approval,
    "propose_approval_decision": _oa.propose_approval_decision,
    "submit_approval": _oa.submit_approval,
    "list_my_approvals": _oa.list_my_approvals,
    "update_approval": _oa.update_approval,
    "withdraw_approval": _oa.withdraw_approval,
    "get_employee_info": _hr.get_employee_info,
    "search_employees": _hr.search_employees,
}
