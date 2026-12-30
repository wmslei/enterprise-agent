"""Subagent profiles and specs (docs/12 §9.1-§9.3).

v1 ships a single builtin `worker` profile. The shape follows mature CLI
agents (named role catalog + self-contained task text): a profile defines
WHO the subagent is (role, instructions, optional tool whitelist), while
depth and concurrency are runtime budgets, not profile fields (docs/12 §9.2).
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    description: str   # routing hint shown to the model in the tool schema
    instructions: str  # the subagent's system prompt
    tools: tuple[str, ...] | None = None  # whitelist from the parent-visible set; None = inherit


PROFILES: dict[str, Profile] = {
    "worker": Profile(
        name="worker",
        # Capability boundary: the subagent surface is the parent's minus
        # delegate/create_job (run.loop) — business tools only, no code tools.
        description=("通用执行者：适合企业文档库检索、资料整理、文案起草等可独立完成的"
                     "子任务；只有业务工具，没有代码工具，也不能再委派或提交任务"),
        instructions=(
            "你是一个子代理，负责完成主代理委派的单个独立子任务。\n"
            "规则：\n"
            "- 任务描述是自包含的，你看不到主会话的上下文；不要向用户提问，直接用已有信息完成；\n"
            "- 用可用工具完成任务，最后返回简明的结果摘要（主代理会基于它向用户投递）；\n"
            "- 不要编造：信息不足时，在结果中如实说明。"
        ),
    ),
}


@dataclass
class SubagentSpec:
    """Marks a run_tools_loop invocation as a subagent run (docs/12 §2.3).

    Depth is a runtime budget, not profile state: a subagent run is a leaf —
    it gets neither delegate nor create_job, so nesting cannot exceed 1.
    """
    profile: Profile