"""Panel job router (docs/12 §7): kind registry + forwarding endpoints.

The control plane is the sole bridge between agent_core and internal systems
for job traffic — agent_core never talks to an internal system directly, and
user vault tokens are injected here on-behalf-of (same as the MCP tool path).
"""

# NOTE: no router import here — control_plane.tenants imports this package's
# registry, and the router imports tenants; eager re-export would cycle.
from control_plane.jobs.registry import JOB_KINDS, JobKind

__all__ = ["JOB_KINDS", "JobKind"]