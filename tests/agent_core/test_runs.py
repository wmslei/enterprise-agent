import asyncio

import pytest

from agent_core import db
from agent_core.llm.base import LLMError, LLMResponse, ToolCall
from agent_core.llm.mock import call, text

pytestmark = pytest.mark.anyio


async def ready(env, uid="zhangsan"):
    r = await env.bind(uid)
    assert r.status_code == 200
    return env.users[uid]


async def test_simple_reply_goes_to_original_context(env):
    uid = await ready(env)
    env.llm.script.append(text("你好，张三"))
    await env.message("zhangsan", "你好")
    await env.settle()
    msg = env.conn.to(uid)[0]
    assert msg["current"]["text"] == "你好，张三"
    p = msg["payload"]
    assert p["delivery"]["mode"] == "reply"
    assert p["context"]["conversation_id"] == "c_zhangsan" and p["context"]["channel_metadata"] == {"k": "v"}
    # session remembers the exchange; second turn sees it
    env.llm.script.append(text("ok"))
    await env.message("zhangsan", "再来")
    await env.settle()
    history = [m["content"] for m in env.llm.calls[-1][0] if m["role"] in ("user", "assistant")]
    assert "你好" in history and "你好，张三" in history


async def test_one_run_at_a_time_and_queued_messages_merge(env):
    uid = await ready(env)
    gate = asyncio.Event()
    running = {"now": 0, "max": 0}

    async def first(messages, tools):
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        await gate.wait()
        running["now"] -= 1
        return text("r1")

    async def second(messages, tools):
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        running["now"] -= 1
        return text("r2")

    env.llm.script += [first, second]
    await env.message("zhangsan", "A")
    await asyncio.sleep(0.05)
    await env.message("zhangsan", "B")
    await env.message("zhangsan", "C")
    await asyncio.sleep(0.05)
    gate.set()
    await env.settle()
    assert running["max"] == 1
    assert len(env.llm.calls) == 2
    assert env.llm.calls[1][0][-1]["content"] == "B\nC"
    assert sorted(env.conn.texts(uid)) == ["r1", "r2"]


async def test_queue_full_rejects_new_messages(env):
    uid = await ready(env)
    env.core.s.queue_max = 2
    gate = asyncio.Event()

    async def block(messages, tools):
        await gate.wait()
        return text("x")

    env.llm.script.append(block)
    await env.message("zhangsan", "1")
    await asyncio.sleep(0.05)
    for i in range(4):
        await env.message("zhangsan", f"q{i}")
    await env.core.inbox.drain()
    await env.core.outbox.process_due()
    assert "消息较多，请稍后再试" in env.conn.texts(uid)
    gate.set()
    await env.settle()


async def test_stop_cancels_run_and_clears_queue_without_waiting(env):
    uid = await ready(env)

    async def forever(messages, tools):
        await asyncio.sleep(60)

    env.llm.script.append(forever)
    await env.message("zhangsan", "long task")
    await asyncio.sleep(0.05)
    await env.message("zhangsan", "queued")
    await env.message("zhangsan", "/stop")
    await asyncio.wait_for(env.settle(), 5)
    assert "已停止" in env.conn.texts(uid)
    statuses = [r["status"] for r in await db.fetchall(env.core.conn, "SELECT status FROM runs")]
    assert statuses == ["cancelled"]
    assert len(env.llm.calls) == 1  # the queued message was dropped


async def test_users_do_not_leak_into_each_other(env, mi_conn):
    a = await ready(env, "zhangsan")
    b = await ready(env, "lisi")
    seen = {}

    def spy(who):
        def h(messages, tools):
            if not any(m["role"] == "tool" for m in messages):
                return call("get_approval", approval_id="ap_1001")
            seen[who] = [m["content"] for m in messages if m["role"] == "tool"][0]
            return text(f"done-{who}")
        return h

    env.llm.script += [spy("a"), spy("a")]
    await env.message("zhangsan", "A的请求")
    await env.settle()
    env.llm.script += [spy("b"), spy("b")]
    await env.message("lisi", "B的请求")
    await env.settle()
    assert env.conn.texts(a) == ["done-a"] and env.conn.texts(b) == ["done-b"]
    sess = {r["agent_user_id"] for r in await db.fetchall(env.core.conn, "SELECT agent_user_id FROM session_messages")}
    assert sess == {a, b}
    for who, uid_, name in (("a", a, "张三"), ("b", b, "李四")):
        tool_calls = (await db.fetchone(
            env.core.conn,
            "SELECT COUNT(*) c FROM audit_log WHERE agent_user_id=? AND action='tool.call'", (uid_,)))["c"]
        assert tool_calls == 1


async def test_step_limit_and_timeout_end_run_with_notice(env):
    uid = await ready(env)
    env.core.s.run_max_steps = 3
    env.llm.default = lambda m, t: call("list_pending_approvals")
    await env.message("zhangsan", "loop")
    await env.settle()
    assert env.conn.texts(uid)[-1] == "处理时间过长，已中止"
    assert (await db.fetchone(env.core.conn, "SELECT status FROM runs"))["status"] == "failed"

    env.core.s.run_timeout = 0.1

    async def slow(messages, tools):
        await asyncio.sleep(5)

    env.llm.script.append(slow)
    await env.message("zhangsan", "slow")
    await env.settle()
    assert env.conn.texts(uid).count("处理时间过长，已中止") == 2


async def test_llm_failure_gives_generic_message_and_audit(env):
    uid = await ready(env)

    def boom(messages, tools):
        raise LLMError("secret-detail")

    env.llm.script.append(boom)
    await env.message("zhangsan", "x")
    await env.settle()
    shown = env.conn.texts(uid)[-1]
    assert "secret-detail" not in shown and "抱歉" in shown
    assert (await db.fetchone(env.core.conn, "SELECT status FROM runs"))["status"] == "failed"


async def test_slow_run_sends_placeholder_then_updates_it(env):
    uid = await ready(env)
    env.core.s.placeholder_delay = 0.05

    async def slow(messages, tools):
        await asyncio.sleep(0.3)
        return text("final")

    env.llm.script.append(slow)
    await env.message("zhangsan", "x")
    await env.core.inbox.drain()
    await asyncio.sleep(0.15)
    await env.core.outbox.process_due()
    assert env.conn.texts(uid) == ["正在处理…"]
    await env.settle()
    msgs = env.conn.to(uid)
    assert len(msgs) == 1 and msgs[0]["current"]["text"] == "final"
    assert env.conn.updates[0][1]["seq"] == 2


async def test_fast_run_sends_only_final_reply(env):
    uid = await ready(env)
    env.llm.script.append(text("quick"))
    await env.message("zhangsan", "x")
    await env.settle()
    assert env.conn.texts(uid) == ["quick"] and env.conn.updates == []


async def test_compaction_summarizes_old_history(env):
    uid = await ready(env)
    env.core.s.session_max_chars = 300
    env.core.session.max_chars = 300
    for i in range(6):
        env.llm.script.append(text("答复" + "x" * 80))
        await env.message("zhangsan", f"问题{i}" + "y" * 80)
        await env.settle()
        env.llm.script.clear()
    assert await env.core.session.summary(uid) != ""
    compacted = (await db.fetchone(
        env.core.conn, "SELECT COUNT(*) c FROM session_messages WHERE compacted=1"))["c"]
    live = (await db.fetchone(
        env.core.conn, "SELECT COUNT(*) c FROM session_messages WHERE compacted=0"))["c"]
    assert compacted > 0 and live > 0


async def test_stale_running_runs_become_interrupted_on_start(env):
    uid = await ready(env)
    await db.run(env.core.conn,
                 "INSERT INTO runs(run_id,agent_user_id,status,input_text,context_json,started_at) "
                 "VALUES('run_old',?, 'running','x','{\"conversation_id\":\"c_zhangsan\",\"channel_metadata\":{}}',1)",
                 (uid,))
    await env.core.runs.interrupt_stale()
    await env.settle()
    assert (await db.fetchone(
        env.core.conn, "SELECT status FROM runs WHERE run_id='run_old'"))["status"] == "interrupted"
    assert "处理被中断，请重试" in env.conn.texts(uid)


async def test_session_has_no_cross_user_view(env):
    a = await ready(env, "zhangsan")
    b = await ready(env, "lisi")
    await env.core.session.append(a, "user", "secret-of-a")
    assert all("secret-of-a" not in m["content"] for m in await env.core.session.history(b, "n"))
