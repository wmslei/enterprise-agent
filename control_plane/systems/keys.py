"""System keys targeted by the bundled v1 tool suite (docs/10 §8).

Single source of truth for business code that *calls* a system (the approvals
workflow, MCP tool handlers), so the key literals are not scattered across
call sites. Pure declarations stay literal: Tool registries' metadata,
SYSTEM_EVENTS (common/models.py) and the mock fixtures. Startup validation
(control_plane/app.py) checks every declared system is registered in
OAUTH_SYSTEMS_JSON.
"""

SYSTEM_OA = "oa"  # approvals + docs
SYSTEM_HR = "hr"  # read-only HR queries