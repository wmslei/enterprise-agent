"""The delegate tool (docs/12 §9.3): synchronous subagent delegation.

Built per run like create_job: it needs the agent/session handles and the
parent RunUsage so the subagent's token usage merges into the parent's
terminal event (docs/12 §2.3). The subagent itself is a leaf — fresh
context (no main-session history), no delegate/create_job inside — so a
run_tools_loop subagent-mode invocation drives it.

Multiple delegate calls in one model turn execute serially in call order,
which keeps result ordering deterministic for the model.
"""

import logging

from pydantic import BaseModel, Field

from agent_core.llm.base import ToolSpec
from agent_core.mcp.host import MCPAuthorizationLost, MCPAuthorizationRequired
from agent_core.subagent import PROFILES, SubagentSpec
from agent_core.tools.registry import Tool

log = logging.getLogger("agent_core")

DELEGATE_DESCRIPTION = (
    "把一个独立子任务委派给子代理并等待其结果返回。子代理看不到主会话上下文，"
    "任务描述必须自包含。适用于秒级到分钟级、主 run 等得起的子任务；"
    "更长或无需等待的任务用 create_job(kind=subagent)。"
    # Capability parity (same rationale as create_job kind=subagent): the
    # subagent surface is the parent's minus delegate/create_job, so tasks
    # that require submitting a job can never be delegated.
    "子代理与你有相同工具（除 delegate/create_job 外）：你完成不了的事它也完成不了；"
    "需要提交任务（如媒体生成）的事委派不了，必须主代理直接 create_job。"
)


class DelegateArgs(BaseModel):
    task: str = Field(min_length=1, max_length=16 * 1024)
    profile: str = "worker"


class DelegateTool(Tool):
    def __init__(self, agent, session_id: str, usage, agent_user_id: str | None = None):
        super().__init__(name="delegate", description=DELEGATE_DESCRIPTION,
                         args=DelegateArgs, risk="write", handler=self._run)
        self._agent = agent
        self._session_id = session_id
        self._usage = usage  # parent RunUsage; subagent tokens merge into it (§2.3)
        self._agent_user_id = agent_user_id  # subagent runs carry the same tool-plane identity (docs/13 §5.4)

    def spec(self) -> ToolSpec:
        schema = self.args.model_json_schema()
        schema.pop("title", None)
        schema["properties"]["profile"]["enum"] = sorted(PROFILES)
        schema["properties"]["profile"]["description"] = "子代理角色；" + "；".join(
            f"{p.name}: {p.description}" for p in PROFILES.values())
        return ToolSpec(self.name, self.description, schema)

    async def _run(self, ctx, args: DelegateArgs) -> dict:
        # local import: run.loop builds this tool at run start (circular import otherwise)
        from agent_core.run.loop import RunUsage, run_tools_loop

        profile = PROFILES.get(args.profile)
        if profile is None:
            return {"error": f"未知的子代理角色：{args.profile}"}
        sub_usage = RunUsage()
        try:
            reply = await run_tools_loop(
                self._agent, self._session_id, ctx.run_id, args.task, None,
                usage=sub_usage, subagent=SubagentSpec(profile=profile),
                agent_user_id=self._agent_user_id)
        except (MCPAuthorizationLost, MCPAuthorizationRequired):
            raise  # run-level auth failure propagates to the parent run (§6.3)
        except Exception:
            log.exception("delegate subagent failed")
            return {"error": "子代理执行失败"}  # failure isolation (§11): the parent continues
        self._usage.merge(sub_usage)
        return {"result": reply}


def build_delegate(agent, session_id: str, usage, agent_user_id: str | None = None) -> Tool:
    return DelegateTool(agent, session_id, usage, agent_user_id)