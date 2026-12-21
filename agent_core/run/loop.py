import json
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from agent_core import db
from agent_core.run.wrap import new_nonce, wrap_data
from agent_core.tools.registry import ToolContext
from common import clock

SYSTEM_PROMPT = (Path(__file__).parent / "system_prompt.txt").read_text(encoding="utf-8")
STEP_LIMIT_TEXT = "处理时间过长，已中止"


async def build_messages(agent, session_id: str, nonce: str, user_text: str) -> list[dict]:
    meta = f"当前时间：{datetime.fromtimestamp(clock.now()):%Y-%m-%d %H:%M}"
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": meta},
        *await agent.session.history(session_id, nonce),
        {"role": "user", "content": user_text},
    ]


async def run_tools_loop(agent, session_id: str, run_id: str, user_text: str,
                         context: dict | None) -> str:
    nonce = new_nonce()
    messages = await build_messages(agent, session_id, nonce, user_text)
    registry = agent.tools
    specs = registry.specs()
    ctx = ToolContext(run_id=run_id, context=context)

    for step in range(agent.s.run_max_steps):
        await db.run(agent.conn, "UPDATE runs SET steps=? WHERE run_id=?", (step + 1, run_id))
        resp = await agent.llm.chat(messages, specs)
        if not resp.tool_calls:
            return (resp.text or "").strip() or "（没有可返回的内容）"
        messages.append({
            "role": "assistant", "content": resp.text or None,
            "tool_calls": [{"id": c.id, "type": "function",
                            "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)}}
                           for c in resp.tool_calls],
        })
        for c in resp.tool_calls:
            result, _status = await _call_tool(registry, ctx, c)
            messages.append({"role": "tool", "tool_call_id": c.id,
                             "content": wrap_data(nonce, f"tool.{c.name}", json.dumps(result, ensure_ascii=False))})
    return STEP_LIMIT_TEXT


async def _call_tool(registry, ctx: ToolContext, call) -> tuple[dict, str]:
    tool = registry.get(call.name)
    if not tool:
        return {"error": f"未知工具：{call.name}"}, "unknown_tool"
    try:
        args = tool.args.model_validate(call.arguments)
    except ValidationError:
        return {"error": "参数不符合要求"}, "invalid_args"
    try:
        return await tool.handler(ctx, args), "ok"
    except Exception:
        return {"error": "工具执行失败"}, "error"
