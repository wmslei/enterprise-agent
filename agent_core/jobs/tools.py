"""The create_job tool (docs/12 §9.4).

Built per run because its kind enum merges the builtin registry with the
panel's per-user discovery results (§7.3); the model-facing schema carries the
dynamic enum while CreateJobArgs stays permissive — the handler re-checks the
kind so a race (kind retired between discovery and call) becomes an error tool
result the model can self-correct from, never a dead run.
"""

import json
import logging
import sqlite3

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
    "回复中引用的 job_id 必须逐字来自本工具本次的实际返回，不得编造，也不得引用历史消息中的编号。"
)


class CreateJobArgs(BaseModel):
    kind: str
    args: dict = Field(default_factory=dict)


class CreateJobTool(Tool):
    """A Tool whose spec() carries the per-run dynamic kind enum."""

    def __init__(self, agent, session_id: str, by_kind: dict, agent_user_id: str | None = None,
                 tenant_id: str | None = None):
        super().__init__(name="create_job", description=CREATE_JOB_DESCRIPTION,
                         args=CreateJobArgs, risk="write", handler=self._submit)
        self._agent = agent
        self._session_id = session_id
        self._by_kind = by_kind
        self._agent_user_id = agent_user_id  # persisted on the jobs row (docs/13 §5.4)
        self._tenant_id = tenant_id  # docs/14 T1: header passthrough to the panel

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
        kind = desc["kind"]
        client = self._agent.jobs.client()
        if client is None:  # job plane disabled between discovery and call
            return {"error": "任务服务不可用"}
        # Local job id generated BEFORE the external submit and handed to the
        # job server, which echoes it back on status/callback (§7.4): the
        # callback then correlates by primary key, not by handle guessing.
        job_id = new_id("job")
        try:
            out = await client.submit(self._session_id, ctx.run_id, kind, args.args, job_id,
                                      agent_user_id=self._agent_user_id, tenant_id=self._tenant_id)
        except (MCPAuthorizationLost, MCPAuthorizationRequired):
            raise  # run-level auth failure (§7.5), handled by the run loop, not fed to the model
        except JobError as e:
            return {"error": f"任务提交失败：{e.code}"}
        now = clock.now()
        try:
            async with db.tx(self._agent.conn):
                await db.run(self._agent.conn,
                             "INSERT INTO jobs(job_id,kind,tenant_id,session_id,origin_run_id,"
                             "status,args_json,out_job_id,created_at,updated_at,agent_user_id) "
                             "VALUES(?,?,?,?,?,'running',?,?,?,?,?)",
                             job_id, kind, self._tenant_id, self._session_id, ctx.run_id,
                             json.dumps(args.args, ensure_ascii=False),
                             out.get("out_job_id"), now, now, self._agent_user_id)
        except sqlite3.IntegrityError:
            # The unique (tenant_id, kind, out_job_id) index (§8.2, docs/14)
            # rejected a handle the tenant's panel already handed out for this
            # kind. The external job exists but is untrackable here — surface
            # it loudly instead of crashing the run; the orphan is logged for ops.
            log.error("job submit returned duplicate out_job_id %r (tenant=%r kind=%r); "
                      "the external job is orphaned", out.get("out_job_id"), self._tenant_id, kind)
            return {"error": f"任务提交失败：任务服务器返回了重复的 out_job_id（{out.get('out_job_id')}）"}
        return {"job_id": job_id, "status": "submitted"}

    async def _submit_builtin(self, ctx, args: CreateJobArgs) -> dict:
        """kind=subagent (docs/12 §8.4): in-process executor, no panel call.

        Starts as status='submitted' with no out_job_id (excluded from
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
                         "INSERT INTO jobs(job_id,kind,tenant_id,session_id,origin_run_id,status,"
                         "args_json,out_job_id,created_at,updated_at,agent_user_id) "
                         "VALUES(?,?,?,?,?,'submitted',?,NULL,?,?,?)",
                         job_id, args.kind, self._tenant_id, self._session_id, ctx.run_id,
                         json.dumps({"task": validated.task, "profile": validated.profile},
                                    ensure_ascii=False),
                         now, now, self._agent_user_id)
        await try_dispatch(self._agent)
        return {"job_id": job_id, "status": "submitted"}


def build_create_job(agent, session_id: str, discovered: list[dict],
                     agent_user_id: str | None = None,
                     tenant_id: str | None = None) -> Tool:
    """One create_job tool for this run (docs/12 §9.4, docs/14 T3).

    `discovered` are the panel's kind descriptors for the resolved user, under
    their bare names (the panel already scoped them to the tenant). External
    kinds join the enum under the bare kind name; a discovered kind that
    collides with a builtin kind is skipped (builtins win). Discovery
    degradation only drops external kinds, so the tool always exists.
    """
    by_kind = dict(builtin_kinds())
    for d in discovered:
        if d.get("kind"):
            if d["kind"] in by_kind:
                log.warning("discovered job kind %r collides with a builtin kind; skipping",
                            d["kind"])
                continue
            by_kind[d["kind"]] = d
    return CreateJobTool(agent, session_id, by_kind, agent_user_id, tenant_id=tenant_id)