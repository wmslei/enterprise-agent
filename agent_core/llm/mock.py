import inspect
import re
from typing import Callable

from agent_core.llm.base import LLMResponse, ToolCall, ToolSpec

Handler = Callable[[list[dict], list[ToolSpec]], LLMResponse]


class MockLLM:
    """Scripted LLM for tests and key-less demos.

    `script` is a list of LLMResponse (or callables) consumed in order; when it is
    exhausted, or empty, `default` decides. `.calls` records every request.
    """

    def __init__(self, script: list | None = None, default: Handler | None = None):
        self.script = list(script or [])
        self.default = default or demo_handler
        self.calls: list[tuple[list[dict], list[ToolSpec]]] = []

    async def chat(self, messages: list[dict], tools: list[ToolSpec]) -> LLMResponse:
        self.calls.append(([dict(m) for m in messages], list(tools)))
        if self.script:
            item = self.script.pop(0)
            res = item(messages, tools) if callable(item) else item
        else:
            res = self.default(messages, tools)
        return await res if inspect.isawaitable(res) else res


def text(s: str) -> LLMResponse:
    return LLMResponse(text=s)


def call(name: str, call_id: str = "c1", **arguments) -> LLMResponse:
    return LLMResponse(tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)])


def demo_handler(messages: list[dict], tools: list[ToolSpec]) -> LLMResponse:
    """Tiny keyword heuristic so the system is usable without an LLM key."""
    last = messages[-1]
    names = {t.name for t in tools}

    def find(suffix: str) -> str | None:
        """Resolve a builtin/MCP tool name regardless of the mcp__<system>__ prefix."""
        for n in names:
            if n == suffix or n.endswith("__" + suffix):
                return n
        return None

    q = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    if last["role"] == "tool":
        return LLMResponse(text="（演示模式）已获取结果：\n" + last["content"][:600])
    if "待办" in q and find("list_pending_approvals"):
        return call(find("list_pending_approvals"))
    if q.startswith("查员工") and find("search_employees"):
        return call(find("search_employees"), query=q[3:].strip())
    m = re.search(r"ap_\d+", q)
    if m and find("get_approval"):
        return call(find("get_approval"), approval_id=m.group(0))
    if find("search_docs"):
        return call(find("search_docs"), query=q)
    return text("（演示模式）我收到了：" + q)
