import asyncio
import json

from agent_core import db
from agent_core.errors import AuthorizationLost
from agent_core.llm.base import LLMError
from agent_core.run.loop import STEP_LIMIT_TEXT, run_tools_loop
from common import clock
from common.ids import new_id


class UserRuns:
    def __init__(self):
        self.queue: list[tuple[str, dict | None]] = []
        self.worker: asyncio.Task | None = None
        self.current: asyncio.Task | None = None


class RunManager:
    """At most one run per user; extra messages wait in a bounded in-memory queue and are merged."""

    def __init__(self, core):
        self.core = core
        self.users: dict[str, UserRuns] = {}

    def _u(self, uid: str) -> UserRuns:
        return self.users.setdefault(uid, UserRuns())

    # --- public -----------------------------------------------------------------

    async def submit(self, uid: str, text: str, context: dict | None) -> None:
        u = self._u(uid)
        if len(u.queue) >= self.core.s.queue_max:
            await self.core.reply(uid, "消息较多，请稍后再试", context)
            return
        u.queue.append((text, context))
        if not u.worker or u.worker.done():
            u.worker = asyncio.create_task(self._worker(uid))

    def cancel_user(self, uid: str) -> bool:
        """Cancel the running run and clear the queue. Returns whether anything was active."""
        u = self.users.get(uid)
        if not u:
            return False
        active = bool(u.queue) or bool(u.current and not u.current.done())
        u.queue.clear()
        if u.current and not u.current.done():
            u.current.cancel()
        return active

    def is_busy(self, uid: str) -> bool:
        u = self.users.get(uid)
        return bool(u and (u.queue or (u.worker and not u.worker.done())))

    async def drain(self) -> None:
        """Wait until every run has finished (tests, shutdown)."""
        while True:
            tasks = [u.worker for u in self.users.values() if u.worker and not u.worker.done()]
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        for u in self.users.values():
            u.queue.clear()
            for t in (u.current, u.worker):
                if t and not t.done():
                    t.cancel()
        await asyncio.gather(*[t for u in self.users.values() for t in (u.current, u.worker) if t],
                             return_exceptions=True)

    async def interrupt_stale(self) -> None:
        """At startup, anything still `running` belonged to a dead process."""
        rows = await db.fetchall(self.core.conn,
                                 "SELECT run_id,agent_user_id,context_json FROM runs WHERE status='running'")
        for r in rows:
            async with db.tx(self.core.conn):
                await db.run(self.core.conn, "UPDATE runs SET status='interrupted', finished_at=? WHERE run_id=?",
                             clock.now(), r["run_id"])
                await self.core.audit.write(r["agent_user_id"], "core", "run.interrupted", r["run_id"])
            ctx = json.loads(r["context_json"]) if r["context_json"] else None
            if await self.core.identity.status(r["agent_user_id"]) == "active":
                await self.core.reply(r["agent_user_id"], "处理被中断，请重试", ctx)

    # --- internals --------------------------------------------------------------

    async def _worker(self, uid: str) -> None:
        u = self._u(uid)
        while u.queue:
            items, u.queue = u.queue, []
            text = "\n".join(t for t, _ in items)
            context = items[-1][1]
            u.current = asyncio.create_task(self._execute(uid, text, context))
            try:
                await u.current
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            except Exception:
                pass
            u.current = None

    async def _execute(self, uid: str, text: str, context: dict | None) -> None:
        core = self.core
        run_id = new_id("run")
        async with db.tx(core.conn):
            await db.run(
                core.conn,
                "INSERT INTO runs(run_id,agent_user_id,status,input_text,context_json,started_at) "
                "VALUES(?,?,'running',?,?,?)",
                run_id, uid, text, json.dumps(context) if context else None, clock.now())
            await core.audit.write(uid, "core", "run.started", run_id)

        placeholder: dict = {}

        async def _placeholder():
            await asyncio.sleep(core.s.placeholder_delay)
            placeholder["msg_id"] = await core.outbox.send(uid, {"type": "text", "text": "正在处理…"}, context,
                                                           mode="reply")

        ph_task = asyncio.create_task(_placeholder())
        status, error, reply = "succeeded", None, None
        try:
            async with asyncio.timeout(core.s.run_timeout):
                reply = await run_tools_loop(core, uid, run_id, text, context)
            if reply == STEP_LIMIT_TEXT:
                status, error = "failed", "step_limit"
        except asyncio.CancelledError:
            status = "cancelled"
        except TimeoutError:
            status, error, reply = "failed", "timeout", STEP_LIMIT_TEXT
        except AuthorizationLost:
            status, error = "failed", "authorization_lost"
            await core.notify_reauth(uid)
        except LLMError as e:
            status, error, reply = "failed", f"llm:{e}", "抱歉，处理时出现问题，请稍后重试。"
        except Exception as e:
            status, error, reply = "failed", f"error:{type(e).__name__}", "抱歉，处理时出现问题，请稍后重试。"
        finally:
            ph_task.cancel()

        async with db.tx(core.conn):
            await db.run(core.conn, "UPDATE runs SET status=?, finished_at=?, error=? WHERE run_id=?",
                         status, clock.now(), error, run_id)
            await core.audit.write(uid, "core", f"run.{status}", run_id, {"error": error} if error else {})

        if status == "cancelled":
            if placeholder.get("msg_id"):
                await core.outbox.update(uid, placeholder["msg_id"], {"type": "text", "text": "已停止"})
            return
        await core.session.append(uid, "user", text, run_id)
        if reply is not None:
            await core.session.append(uid, "assistant", reply, run_id)
            card = await db.fetchone(core.conn, "SELECT COUNT(*) c FROM pending_actions WHERE origin=?",
                                     (f"run:{run_id}",))
            if status == "succeeded" and card and card["c"]:
                # A confirm card issued during this run is the deliverable; a trailing
                # text reply would only duplicate it, so retire the placeholder instead.
                if placeholder.get("msg_id"):
                    await core.outbox.update(uid, placeholder["msg_id"], {"type": "deleted"})
            else:
                message = {"type": "text", "text": reply}
                if placeholder.get("msg_id"):
                    await core.outbox.update(uid, placeholder["msg_id"], message)
                else:
                    await core.outbox.send(uid, message, context, mode="reply")
        elif placeholder.get("msg_id"):
            await core.outbox.update(uid, placeholder["msg_id"], {"type": "text", "text": "授权已失效，请重新授权后再试"})
        try:
            await core.session.maybe_compact(uid, core.llm)
        except Exception:
            pass
