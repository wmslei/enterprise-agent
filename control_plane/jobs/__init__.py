"""Panel job router (docs/12 §7): kind registry + forwarding endpoints.

The control plane is the sole bridge between agent_core and internal systems
for job traffic — agent_core never talks to an internal system directly, and
user vault tokens are injected here on-behalf-of (same as the MCP tool path).
"""

from control_plane.jobs.registry import JOB_KINDS, JobKind, get_kind
from control_plane.jobs.router import router as jobs_router

__all__ = ["JOB_KINDS", "JobKind", "get_kind", "jobs_router"]