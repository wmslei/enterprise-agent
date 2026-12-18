import json

from openai import AsyncOpenAI

from agent_core.llm.base import LLMError, LLMResponse, ToolCall, ToolSpec


class OpenAICompatLLM:
    def __init__(self, base_url: str, api_key: str, model: str):
        self.model = model
        self.client = AsyncOpenAI(base_url=base_url or None, api_key=api_key, timeout=60, max_retries=2)

    async def chat(self, messages: list[dict], tools: list[ToolSpec]) -> LLMResponse:
        kwargs = {}
        if tools:
            kwargs["tools"] = [
                {"type": "function", "function": {"name": t.name, "description": t.description,
                                                  "parameters": t.parameters}} for t in tools]
        try:
            r = await self.client.chat.completions.create(model=self.model, messages=messages, **kwargs)
        except Exception as e:
            raise LLMError(type(e).__name__) from e
        msg = r.choices[0].message
        calls = []
        for c in msg.tool_calls or []:
            try:
                args = json.loads(c.function.arguments or "{}")
            except ValueError:
                args = {"__invalid_json__": True}
            calls.append(ToolCall(id=c.id, name=c.function.name, arguments=args))
        return LLMResponse(text=msg.content, tool_calls=calls)
