import json
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from agent_core import db
from agent_core.errors import AuthorizationLost, InternalError, Unavailable
from agent_core.run.wrap import new_nonce, wrap_data
from agent_core.tools.builtin import args_hash
from agent_core.tools.registry import ToolContext
from common import clock

SYSTEM_PROMPT = (Path(__file__).parent / "system_prompt.txt").read_text(encoding="utf-8")
STEP_LIMIT_TEXT = "处理时间过长，已中止"


async def build_messages(core, uid: str, nonce: str, user_text: str) -> list[dict]:
    u = await core.identity.get(uid)
    meta = f"当前用户：{u['display_name'] if u else ''}\n当前时间：{datetime.fromtimestamp(clock.now()):%Y-%m-%d %H:%M}"
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": meta},
        *await core.session.history(uid, nonce),
        {"role": "user", "content": user_text},
    ]


async def run_tools_loop(core, uid: str, run_id: str, user_text: str, context: dict | None) -> str:
    nonce = new_nonce()
    messages = await build_messages(core, uid, nonce, user_text)
    registry = core.tools
    specs = registry.specs()
    ctx = ToolContext(uid, run_id, core.internal.for_user(uid), core, context)

    for step in range(core.s.run_max_steps):
        await db.run(core.conn, "UPDATE runs SET steps=? WHERE run_id=?", (step + 1, run_id))
        resp = await core.llm.chat(messages, specs)
        if not resp.tool_calls:
            return (resp.text or "").strip() or "（没有可返回的内容）"
        messages.append({
            "role": "assistant", "content": resp.text or None,
            "tool_calls": [{"id": c.id, "type": "function",
                            "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)}}
                           for c in resp.tool_calls],
        })
        for c in resp.tool_calls:
            result, status = await _call_tool(registry, ctx, c)
            await core.audit.write(uid, f"run:{run_id}", "tool.call", c.name,
                                   {"args_hash": args_hash(c.arguments), "status": status})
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
    except AuthorizationLost:
        raise
    except InternalError as e:
        msg = "没有权限或不存在" if e.status in (403, 404) else f"内部系统返回错误：{e.code}"
        return {"error": msg}, f"http_{e.status}"
    except Unavailable:
        return {"error": "内部系统暂时不可用"}, "unavailable"
    except Exception:
        return {"error": "工具执行失败"}, "error"
