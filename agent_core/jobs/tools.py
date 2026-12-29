"""The create_job tool (docs/12 §9.4).

Built per run because its kind enum merges the builtin registry with the
panel's per-user discovery results (§7.3); the model-facing schema carries the
dynamic enum while CreateJobArgs stays permissive — the handler re-checks the
kind so a race (kind retired between discovery and call) becomes an error tool
result the model can self-correct from, never a dead run.
"""

import json
import logging

from pydantic import BaseModel, Field, ValidationError

from agent_core import db
from agent_core.jobs.builtin import SubagentJobArgs, builtin_kinds, try_dispatch
from agent_core.jobs.client import JobError
from agent_core.llm.base import ToolSpec
from agent_core.mcp.host import MCPAuthorizationLost, MCPAuthorizationRequired
from agent_core.subagent import PROFILES
from agent_core.tools.registry import Tool
from common import clock
from common.ids import new_id

log = logging.getLogger("agent_core")

CREATE_JOB_DESCRIPTION = (
    "提交长耗时后台任务，立即返回 job_id；任务完成后会自动通知你，由你组织对用户的投递。"
    "适用于等不起的任务；等得起的短子任务优先用 delegate。"
)


class CreateJobArgs(BaseModel):
    kind: str
    args: dict = Field(default_factory=dict)


class CreateJobTool(Tool):
    """A Tool whose spec() carries the per-run dynamic kind enum."""

    def __init__(self, agent, session_id: str, by_kind: dict):
        super().__init__(name="create_job", description=CREATE_JOB_DESCRIPTION,
                         args=CreateJobArgs, risk="write", handler=self._submit)
        self._agent = agent
        self._session_id = session_id
        self._by_kind = by_kind

    def spec(self) -> ToolSpec:
        schema = {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": sorted(self._by_kind),
                         "description": "任务类型"},
                "args": {"type": "object", "description": "按该 kind 的 args_schema 传参"},
            },
            "required": ["kind", "args"],
        }
        # kind descriptors carry model-facing docs (docs/12 §9.4): the schema
        # only has a bare enum, so descriptions + args_schema go in the text.
        kinds_doc = "\n".join(
            f"- {k}: {d.get('description', '')} args_schema: "
            f"{json.dumps(d.get('args_schema') or {}, ensure_ascii=False)}"
            for k, d in sorted(self._by_kind.items()))
        return ToolSpec(self.name, self.description + "\n可用 kind：\n" + kinds_doc, schema)

    async def _submit(self, ctx, args: CreateJobArgs) -> dict:
        desc = self._by_kind.get(args.kind)
        if desc is None:
            return {"error": f"未知或无权限的 kind：{args.kind}"}  # model self-corrects (§7.3)
        if desc.get("builtin"):
            return await self._submit_builtin(ctx, args)
        try:
            out = await self._agent.jobs.client.submit(self._session_id, ctx.run_id,
                                                       args.kind, args.args)
        except (MCPAuthorizationLost, MCPAuthorizationRequired):
            raise  # run-level auth failure (§7.5), handled by the run loop, not fed to the model
        except JobError as e:
            return {"error": f"任务提交失败：{e.code}"}
        job_id = new_id("job")
        now = clock.now()
        async with db.tx(self._agent.conn):
            await db.run(self._agent.conn,
                         "INSERT INTO jobs(job_id,kind,system,session_id,origin_run_id,status,"
                         "args_json,out_job_id,created_at,updated_at) "
                         "VALUES(?,?,?,?,?,'running',?,?,?,?)",
                         job_id, args.kind, desc.get("system"), self._session_id, ctx.run_id,
                         json.dumps(args.args, ensure_ascii=False),
                         out.get("out_job_id"), now, now)
        return {"job_id": job_id, "status": "submitted"}

    async def _submit_builtin(self, ctx, args: CreateJobArgs) -> dict:
        """kind=subagent (docs/12 §8.4): in-process executor, no panel call.

        Starts as status='submitted' with no out_job_id/system (excluded from
        the poller's scan); try_dispatch promotes it to 'running' as soon as
        the concurrency budget allows, else it waits — never rejected (§8.4).
        """
        try:
            validated = SubagentJobArgs.model_validate(args.args)
        except ValidationError:
            return {"error": "参数不符合要求：subagent 需要 task（1-16K 字符），"
                             f"profile 需为 {'/'.join(sorted(PROFILES))} 之一"}
        job_id = new_id("job")
        now = clock.now()
        async with db.tx(self._agent.conn):
            await db.run(self._agent.conn,
                         "INSERT INTO jobs(job_id,kind,system,session_id,origin_run_id,status,"
                         "args_json,out_job_id,created_at,updated_at) "
                         "VALUES(?,?,?,?,?,'submitted',?,NULL,?,?)",
                         job_id, args.kind, None, self._session_id, ctx.run_id,
                         json.dumps({"task": validated.task, "profile": validated.profile},
                                    ensure_ascii=False),
                         now, now)
        await try_dispatch(self._agent)
        return {"job_id": job_id, "status": "submitted"}


def build_create_job(agent, session_id: str, discovered: list[dict]) -> Tool:
    """One create_job tool for this run (docs/12 §9.4).

    `discovered` are the panel's kind descriptors for the resolved user
    (§7.3). Builtin kinds join the enum unconditionally: discovery
    degradation only drops external kinds, so the tool always exists.
    """
    by_kind = {**builtin_kinds(), **{d["kind"]: d for d in discovered if d.get("kind")}}
    return CreateJobTool(agent, session_id, by_kind)