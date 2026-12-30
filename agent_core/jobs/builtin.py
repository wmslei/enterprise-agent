"""Builtin job kinds (docs/12 §4.3, §8.4): kind=subagent — async subagent.

The executor lives in this process, so there is no polling and no external
protocol: create_job starts a detached run (no session-queue slot, no user
message, message.completed suppressed) and the run's terminal state drives
the job transition. Over-budget submissions wait as status='submitted' —
never rejected — and every terminal transition calls try_dispatch() again
to free the concurrency budget.
"""

import json
import logging

from pydantic import BaseModel, Field

from agent_core import db
from agent_core.subagent import PROFILES
from common import clock

log = logging.getLogger("agent_core")

SUBAGENT_DESCRIPTION = (
    "提交异步子代理任务：立即返回 job_id，子代理在后台运行（不占用会话队列），"
    "完成后自动通知你，由你组织对用户的投递。适用于超过主 run 预算或无需等待的任务。"
    "子代理的工具面与你相同（只是不能再 delegate/create_job），且看不到会话历史："
    "你完成不了的事，子代理也完成不了；用户点名要子代理时，若任务超出双方能力，"
    "应直接说明，而不是提交一个注定失败的任务。"
)
SUBAGENT_ARGS_SCHEMA = {
    "type": "object",
    "properties": {
        "task": {"type": "string", "description": "完整的任务描述（子代理看不到主会话历史，任务必须自包含）"},
        "profile": {"type": "string", "enum": sorted(PROFILES), "description": "子代理角色，默认 worker"},
    },
    "required": ["task"],
}


def builtin_kinds() -> dict[str, dict]:
    """Kind descriptors for the create_job enum (docs/12 §9.4).

    Builtin kinds are always available: discovery degradation only drops
    external kinds (§9.4). `system=None` marks them as having no external
    system, so the panel's vault gate never applies.
    """
    return {
        "subagent": {
            "kind": "subagent",
            "description": SUBAGENT_DESCRIPTION,
            "args_schema": SUBAGENT_ARGS_SCHEMA,
            "system": None,
            "builtin": True,
        },
    }


class SubagentJobArgs(BaseModel):
    task: str = Field(min_length=1, max_length=16 * 1024)
    profile: str = "worker"


async def try_dispatch(agent) -> None:
    """Promote waiting subagent jobs while the concurrency budget allows (§8.4).

    Called after every submit and every terminal transition (run completion,
    failure, restart recovery) so the budget is always refilled promptly.
    """
    conn = agent.conn
    running = await db.fetchone(
        conn, "SELECT COUNT(*) AS c FROM jobs WHERE kind='subagent' AND status='running'")
    slots = agent.s.max_concurrent_subagent_jobs - running["c"]
    if slots <= 0:
        return
    rows = await db.fetchall(
        conn, "SELECT * FROM jobs WHERE kind='subagent' AND status='submitted' ORDER BY rowid LIMIT ?",
        (slots,))
    for row in rows:
        job = dict(row)
        # rowcount gate: concurrent transitions can only promote a job once
        n = await db.run(
            conn, "UPDATE jobs SET status='running', updated_at=? WHERE job_id=? AND status='submitted'",
            clock.now(), job["job_id"])
        if n != 1:
            continue
        try:
            args = SubagentJobArgs.model_validate(json.loads(job["args_json"]))
        except Exception:
            # args were validated at submit time; a corrupt row must not wedge
            # the budget — fail it loudly instead of looping on it.
            log.error("subagent job %s has invalid args_json; failing it", job["job_id"])
            await agent.jobs.complete_detached(job["job_id"], error="invalid_args",
                                               message="任务参数无效", deliver=False)
            continue
        try:
            await agent.runs.enqueue_detached(job["session_id"], origin_job_id=job["job_id"],
                                              text=args.task, profile=args.profile)
        except Exception:
            # The rowcount gate above already moved the job to 'running'; without
            # this fallback it would sit orphaned until restart recovery. Fail it
            # now and deliver the notice like any other terminal transition.
            log.exception("failed to dispatch subagent job %s", job["job_id"])
            try:
                await agent.jobs.complete_detached(job["job_id"], error="dispatch_failed",
                                                   message="任务分发失败", deliver=True)
            except Exception:
                log.exception("could not fail subagent job %s after dispatch failure", job["job_id"])
            continue