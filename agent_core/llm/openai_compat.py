import json
from typing import Any

from openai import AsyncOpenAI

from agent_core.llm.base import LLMError, LLMResponse, LLMUsage, ToolCall, ToolSpec


def _as_text(content: Any) -> str | None:
    """Some gateways return content as a list of parts instead of a string."""
    if content is None or isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        return "".join(parts) or None
    return str(content)


class OpenAICompatLLM:
    def __init__(self, base_url: str, api_key: str, model: str, temperature: float | None = None):
        self.model = model
        self.temperature = temperature
        self.client = AsyncOpenAI(base_url=base_url or None, api_key=api_key, timeout=60, max_retries=2)

    async def chat(self, messages: list[dict], tools: list[ToolSpec]) -> LLMResponse:
        kwargs = {}
        if self.temperature is not None:
            # Lower sampling temperature reduces the variance that lets the
            # model skip a tool call and improvise a job id (fabrication probe).
            kwargs["temperature"] = self.temperature
        if tools:
            kwargs["tools"] = [
                {"type": "function", "function": {"name": t.name, "description": t.description,
                                                  "parameters": t.parameters}} for t in tools]
        try:
            r = await self.client.chat.completions.create(model=self.model, messages=messages, **kwargs)
        except Exception as e:
            raise LLMError(f"{type(e).__name__}: {e}") from e
        if not r.choices:
            raise LLMError("empty_choices")
        choice = r.choices[0]
        msg = choice.message
        text = _as_text(msg.content)
        calls = []
        for c in msg.tool_calls or []:
            try:
                args = json.loads(c.function.arguments or "{}")
                if not isinstance(args, dict):
                    args = {"__invalid_json__": True}
            except ValueError:
                args = {"__invalid_json__": True}
            calls.append(ToolCall(id=c.id, name=c.function.name, arguments=args))
        if choice.finish_reason == "length" and text:
            text += "\n（注意：回复因长度限制被截断）"
        return LLMResponse(text=text, tool_calls=calls, usage=_usage(getattr(r, "usage", None)))


def _usage(u: Any) -> LLMUsage | None:
    if u is None:
        return None
    return LLMUsage(input_tokens=int(getattr(u, "prompt_tokens", 0) or 0),
                    output_tokens=int(getattr(u, "completion_tokens", 0) or 0))
