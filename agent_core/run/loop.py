import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agent_core import db
from agent_core.jobs.tools import build_create_job
from agent_core.mcp.host import MCPAuthorizationLost, MCPAuthorizationRequired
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


async def build_messages(agent, session_id: str, nonce: str, user_text: str) -> list[dict]:
    meta = f"当前时间：{datetime.fromtimestamp(clock.now()):%Y-%m-%d %H:%M}"
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": meta},
        *await agent.session.history(session_id, nonce),
        {"role": "user", "content": user_text},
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


async def discover_job_kinds(agent, session_id: str, run_id: str) -> list[dict]:
    """Per-run job-kind discovery across every configured job server
    (docs/12 §7.3, §8.3).

    A capability catalog: a server's availability problems degrade to skipping
    that server (the model simply loses its kinds for this run), while
    authorization failures propagate exactly like the MCP tool plane's — the
    run fails deterministically (§7.5). All servers are queried in parallel;
    each descriptor is tagged with its `server` so create_job can namespace it
    (job__<server>__<kind>) and route the submit back to the owning server.
    """
    servers = agent.job_plane.servers
    if not servers:
        return []

    async def _one(cfg):
        client = agent.jobs.client_for(cfg.name)
        if client is None:
            return []
        try:
            kinds = await client.kinds(session_id, run_id)
        except (MCPAuthorizationLost, MCPAuthorizationRequired):
            raise
        except Exception:
            log.warning("job kinds discovery failed for server %r; its kinds are unavailable "
                        "for this run", cfg.name, exc_info=True)
            return []
        return [{**k, "server": cfg.name} for k in kinds if k.get("kind")]

    results = await asyncio.gather(*(_one(c) for c in servers), return_exceptions=True)
    out: list[dict] = []
    for r in results:
        if isinstance(r, BaseException):
            raise r  # authorization failure: fail the run, like the MCP tool plane (§7.5)
        out.extend(r)
    return out


async def run_tools_loop(agent, session_id: str, run_id: str, user_text: str,
                         context: dict | None, on_start=None, usage: RunUsage | None = None,
                         subagent: "SubagentSpec | None" = None) -> str:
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
        router = await open_tool_plane(agent, session_id, run_id, registry)
    else:
        messages = await build_messages(agent, session_id, nonce, user_text)
        # Tool-plane handshake before run.started (docs/07 §5.2, docs/12 §7.3):
        # MCP servers and job-kind discovery run in parallel; auth failures
        # from either fail the run with no preceding run.started, availability
        # problems degrade (MCP raises, discovery returns []).
        router, job_kinds = await asyncio.gather(
            open_tool_plane(agent, session_id, run_id, agent.tools),
            discover_job_kinds(agent, session_id, run_id),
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
        create_job = build_create_job(agent, session_id, job_kinds)
        router = router.with_tool(create_job).with_tool(build_delegate(agent, session_id, usage))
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
    return STEP_LIMIT_TEXT
