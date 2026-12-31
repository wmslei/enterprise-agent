import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agent_core import db
from agent_core.run.wrap import new_nonce, wrap_data
from agent_core.subagent import SubagentSpec
from agent_core.tools.delegate import build_delegate
from agent_core.tools.registry import ToolContext
from agent_core.tools.router import open_tool_plane
from common import clock

log = logging.getLogger("agent_core")

SYSTEM_PROMPT = (Path(__file__).parent / "system_prompt.txt").read_text(encoding="utf-8")
STEP_LIMIT_TEXT = "处理时间过长，已中止"


@dataclass
class RunUsage:
    """Per-run LLM usage, attached to terminal events (docs/05 §12.4, docs/07 §4.1)."""
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    llm_calls: int = 0
    tool_calls: int = 0

    def to_dict(self) -> dict:
        return {"model": self.model, "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens, "llm_calls": self.llm_calls,
                "tool_calls": self.tool_calls}

    def absorb(self, usage) -> None:
        """Accumulate one LLM response's usage (None when the provider omits it)."""
        self.llm_calls += 1
        if usage is not None:
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens

    def merge(self, other: "RunUsage") -> None:
        """Fold a synchronous subagent's usage into the parent's (docs/12 §2.3).

        Model stays the parent's: the terminal event reports one model.
        """
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.llm_calls += other.llm_calls
        self.tool_calls += other.tool_calls


async def build_messages(agent, session_id: str, nonce: str) -> list[dict]:
    """The current user turn is persisted at run start (queue._execute), so
    history already ends with it — no separate append here."""
    meta = f"当前时间：{datetime.fromtimestamp(clock.now()):%Y-%m-%d %H:%M}"
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": meta},
        *await agent.session.history(session_id, nonce),
    ]


def build_subagent_messages(profile, user_text: str) -> list[dict]:
    """Fresh context for a subagent run (docs/12 §2.3): profile instructions +
    task only — never the main session's history. The delegate/create_job
    tools are withheld by the caller, so depth stays ≤1 (§8.4)."""
    meta = f"当前时间：{datetime.fromtimestamp(clock.now()):%Y-%m-%d %H:%M}"
    return [
        {"role": "system", "content": profile.instructions},
        {"role": "user", "content": meta},
        {"role": "user", "content": user_text},
    ]


async def run_tools_loop(agent, session_id: str, run_id: str, user_text: str,
                         context: dict | None, on_start=None, usage: RunUsage | None = None,
                         subagent: "SubagentSpec | None" = None,
                         agent_user_id: str | None = None,
                         tenant_id: str | None = None) -> str:
    nonce = new_nonce()
    if subagent is not None:
        # Subagent run (docs/12 §2.3, §8.4): fresh context — profile
        # instructions + task, never the parent session history; leaf run:
        # no delegate/create_job, no job-kind discovery, no steps write-back
        # (the parent run owns the steps counter of this run_id).
        messages = build_subagent_messages(subagent.profile, user_text)
        registry = agent.tools.without("delegate", "create_job")
        if subagent.profile.tools is not None:
            registry = registry.only(set(subagent.profile.tools))
        router = await open_tool_plane(agent, session_id, run_id, registry, agent_user_id,
                                       tenant_id=tenant_id)
    else:
        messages = await build_messages(agent, session_id, nonce)
        # Tool-plane handshake before run.started (docs/07 §5.2, docs/12 §7.3):
        # the panel MCP endpoint and the create_job tool (job-kind discovery
        # happens inside it) run in parallel; auth failures from either fail
        # the run with no preceding run.started, availability problems degrade
        # (MCP raises, job discovery returns []).
        router, create_job = await asyncio.gather(
            open_tool_plane(agent, session_id, run_id, agent.tools, agent_user_id,
                            tenant_id=tenant_id),
            agent.jobs.create_job_tool(session_id, run_id, agent_user_id, tenant_id=tenant_id),
        )
    if usage is None:
        usage = RunUsage()
    if usage.model is None:
        usage.model = getattr(agent.llm, "model", None)
    if subagent is None:
        # builtin subagent kind is always in the enum; the tool itself always
        # exists for normal runs (§9.4: discovery degradation only drops
        # external kinds). delegate is synchronous and parent-only; it merges
        # the subagent's usage into this run's usage.
        router = router.with_tool(create_job).with_tool(
            build_delegate(agent, session_id, usage, agent_user_id))
    if on_start is not None:
        await on_start()
    specs = router.specs()
    ctx = ToolContext(run_id=run_id, context=context)

    # The tool-plane connection is stateless HTTP (the triple headers carry all
    # state), so there is nothing to tear down after the loop.
    for step in range(agent.s.run_max_steps):
        if subagent is None:
            await db.run(agent.conn, "UPDATE runs SET steps=? WHERE run_id=?", (step + 1, run_id))
        resp = await agent.llm.chat(messages, specs)
        usage.absorb(resp.usage)
        if not resp.tool_calls:
            return (resp.text or "").strip() or "（没有可返回的内容）"
        usage.tool_calls += len(resp.tool_calls)
        messages.append({
            "role": "assistant", "content": resp.text or None,
            "tool_calls": [{"id": c.id, "type": "function",
                            "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)}}
                           for c in resp.tool_calls],
        })
        # Batch semantics (docs/12 §2.2): delegate calls within one assistant
        # message run concurrently (capped by max_concurrent_delegates, excess
        # waits on the semaphore); other tools run sequentially. Tool results
        # are appended in the original tool_call order either way.
        results: dict[int, dict] = {}
        tasks: dict[int, asyncio.Task] = {}
        sem = asyncio.Semaphore(agent.s.max_concurrent_delegates)

        async def _capped(call_):
            async with sem:
                return await router.call(ctx, call_.name, call_.arguments)

        try:
            for i, c in enumerate(resp.tool_calls):
                if c.name == "delegate":
                    tasks[i] = asyncio.create_task(_capped(c))
                else:
                    results[i] = await router.call(ctx, c.name, c.arguments)
            if tasks:
                done = await asyncio.gather(*tasks.values(), return_exceptions=True)
                for i, r in zip(tasks, done):
                    if isinstance(r, BaseException):
                        raise r  # auth failures propagate; other errors are isolated in the tool
                    results[i] = r
        except BaseException:
            for t in tasks.values():
                t.cancel()
            raise
        for i, c in enumerate(resp.tool_calls):
            messages.append({"role": "tool", "tool_call_id": c.id,
                             "content": wrap_data(nonce, f"tool.{c.name}", json.dumps(results[i], ensure_ascii=False))})
        if subagent is None:
            # Persist the finished step as one tx: assistant tool_calls turn +
            # all its tool results together (docs/05 §3 — full history, no
            # unpaired sequences on replay). Subagent runs never touch the
            # main session (§2.3).
            await agent.session.append_batch(session_id, run_id, [
                ("assistant", {"text": resp.text or None,
                               "tool_calls": [{"id": c.id, "name": c.name, "arguments": c.arguments}
                                              for c in resp.tool_calls]}),
                *[("tool", {"tool_call_id": c.id, "name": c.name,
                            "content": json.dumps(results[i], ensure_ascii=False)})
                  for i, c in enumerate(resp.tool_calls)],
            ])
    return STEP_LIMIT_TEXT
