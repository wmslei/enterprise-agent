"""Unit tests for the OpenAI-compatible LLM client and provider wiring.
The wire shape is faked at the AsyncOpenAI boundary — no network involved."""
import json
from types import SimpleNamespace

import pytest

from agent_core.config import Settings
from agent_core.core import make_llm
from agent_core.llm.base import LLMError, ToolSpec
from agent_core.llm.mock import MockLLM
from agent_core.llm.openai_compat import OpenAICompatLLM, _as_text

pytestmark = pytest.mark.anyio


def _msg(content=None, tool_calls=None):
    return SimpleNamespace(content=content, tool_calls=tool_calls)


def _choice(message, finish_reason="stop"):
    return SimpleNamespace(message=message, finish_reason=finish_reason)


def _response(*choices):
    return SimpleNamespace(choices=list(choices))


def _tool_call(id="call_1", name="search_docs", arguments="{}"):
    return SimpleNamespace(id=id, function=SimpleNamespace(name=name, arguments=arguments))


def _llm(response=None, exc=None, captured=None):
    llm = OpenAICompatLLM("http://llm.test/v1", "k", "test-model")

    async def create(**kwargs):
        if captured is not None:
            captured.update(kwargs)
        if exc:
            raise exc
        return response

    llm.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return llm


async def test_text_passthrough():
    llm = _llm(response=_response(_choice(_msg(content="你好"))))
    r = await llm.chat([{"role": "user", "content": "hi"}], [])
    assert r.text == "你好" and r.tool_calls == []


async def test_tool_calls_parsed():
    llm = _llm(response=_response(_choice(
        _msg(content=None, tool_calls=[
            _tool_call(id="c1", name="search_docs", arguments='{"query": "预算", "top_k": 3}'),
            _tool_call(id="c2", name="get_doc", arguments="{}"),
        ]))))
    r = await llm.chat([], [])
    assert [(c.id, c.name) for c in r.tool_calls] == [("c1", "search_docs"), ("c2", "get_doc")]
    assert r.tool_calls[0].arguments == {"query": "预算", "top_k": 3}


async def test_invalid_json_arguments_marked():
    llm = _llm(response=_response(_choice(_msg(tool_calls=[
        _tool_call(arguments="{not json"),
        _tool_call(id="c2", arguments="[1,2]"),  # valid JSON, wrong shape
    ]))))
    r = await llm.chat([], [])
    assert all(c.arguments == {"__invalid_json__": True} for c in r.tool_calls)


async def test_provider_error_becomes_llm_error():
    llm = _llm(exc=RuntimeError("connection reset"))
    with pytest.raises(LLMError, match="RuntimeError: connection reset"):
        await llm.chat([], [])


async def test_empty_choices_raises():
    llm = _llm(response=_response())
    with pytest.raises(LLMError, match="empty_choices"):
        await llm.chat([], [])


async def test_list_content_is_joined():
    assert _as_text([{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}]) == "ab"
    assert _as_text([]) is None
    llm = _llm(response=_response(_choice(_msg(content=[{"type": "text", "text": "分段回复"}]))))
    assert (await llm.chat([], [])).text == "分段回复"


async def test_length_finish_reason_appends_truncation_note():
    llm = _llm(response=_response(_choice(_msg(content="很长的回复"), finish_reason="length")))
    r = await llm.chat([], [])
    assert r.text.startswith("很长的回复") and "截断" in r.text


async def test_tools_serialized_to_openai_shape():
    captured = {}
    llm = _llm(response=_response(_choice(_msg(content="ok"))), captured=captured)
    spec = ToolSpec(name="search_docs", description="检索文档",
                    parameters={"type": "object", "properties": {"query": {"type": "string"}}})
    await llm.chat([{"role": "user", "content": "hi"}], [spec])
    assert captured["model"] == "test-model"
    assert captured["tools"] == [{"type": "function", "function": {
        "name": "search_docs", "description": "检索文档",
        "parameters": spec.parameters}}]

    captured.clear()
    await _llm(response=_response(_choice(_msg(content="ok"))), captured=captured).chat([], [])
    assert "tools" not in captured  # no tools -> field omitted entirely


async def test_usage_parsed():
    resp = _response(_choice(_msg(content="ok")))
    resp.usage = SimpleNamespace(prompt_tokens=120, completion_tokens=30)
    r = await _llm(response=resp).chat([], [])
    assert r.usage is not None and (r.usage.input_tokens, r.usage.output_tokens) == (120, 30)


async def test_usage_absent_is_none():
    r = await _llm(response=_response(_choice(_msg(content="ok")))).chat([], [])
    assert r.usage is None


# --- provider wiring ---------------------------------------------------------------

def test_make_llm_mock_default():
    assert isinstance(make_llm(Settings()), MockLLM)


def test_make_llm_openai_compat_requires_key_and_model():
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        make_llm(Settings(llm_provider="openai_compat", llm_model="m"))
    with pytest.raises(ValueError, match="LLM_MODEL"):
        make_llm(Settings(llm_provider="openai_compat", llm_api_key="k"))


def test_make_llm_unknown_provider_rejected():
    with pytest.raises(ValueError, match="unknown LLM_PROVIDER"):
        make_llm(Settings(llm_provider="anthropic", llm_api_key="k", llm_model="m"))


def test_make_llm_openai_compat_ok():
    llm = make_llm(Settings(llm_provider="openai_compat", llm_base_url="http://x",
                            llm_api_key="k", llm_model="m"))
    assert isinstance(llm, OpenAICompatLLM) and llm.model == "m"