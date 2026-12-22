import asyncio
import json
import logging

from agent_core import db
from agent_core.events.store import EventStore
from agent_core.llm.base import LLMError
from agent_core.mcp.host import MCPAuthorizationLost, MCPAuthorizationRequired, MCPError
from agent_core.run.loop import STEP_LIMIT_TEXT, RunUsage, run_tools_loop
from common import clock
from common.ids import new_id
from common.models import AgentMessageIn

log = logging.getLogger("agent_core")

FAIL_TEXT = {
    "step_limit": STEP_LIMIT_TEXT,
    "timeout": STEP_LIMIT_TEXT,
    "authorization_lost": "授权已失效，请重新授权后再试",
    "mcp_unavailable": "工具服务暂不可用，请稍后重试",
}


def _fail_text(error: str | None) -> str:
    if not error:
        return "处理失败，请稍后再试。"
    return FAIL_TEXT.get(error) or "抱歉，处理时出现问题，请稍后重试。"


class SessionRuns:
    def __init__(self):
        self.queue: list[dict] = []  # [{"run_id", "text", "context"}], drained serially
        self.worker: asyncio.Task | None = None
        self.current: asyncio.Task | None = None


class RunManager:
    """At most one run per session; extra messages wait in a bounded queue.

    Runs are DB-persisted from creation and dequeue is claim-based
    (status queued→running), so a restart recovers via recover_queued().
    """

    def __init__(self, agent):
        self.agent = agent
        self.sessions: dict[str, SessionRuns] = {}
        self.events = EventStore(agent.conn)

    def _s(self, session_id: str) -> SessionRuns:
        return self.sessions.setdefault(session_id, SessionRuns())

    # --- public -----------------------------------------------------------------

    async def submit(self, session_id: str, message: AgentMessageIn) -> tuple[int, dict]:
        """Accept one message: allocate run_id, persist, queue, emit run.queued.

        Returns (202, {run_id}) or (429, {error}) when the session queue is full.
        Repeated idempotency_key replays the original run_id.
        """
        conn = self.agent.conn
        row = await db.fetchone(conn, "SELECT run_id FROM runs WHERE idempotency_key=?",
                                (message.idempotency_key,))
        if row:
            return 202, {"run_id": row["run_id"], "replayed": True}
        cnt = await db.fetchone(conn, "SELECT COUNT(*) AS c FROM runs WHERE session_id=? AND status='queued'",
                                (session_id,))
        if cnt["c"] >= self.agent.s.queue_max:
            return 429, {"error": {"code": "queue_full", "message": "会话排队已满，请稍后再试"}}
        run_id = new_id("run")
        async with db.tx(conn):
            await db.run(
                conn,
                "INSERT INTO runs(run_id,session_id,status,input_text,context_json,idempotency_key) "
                "VALUES(?,?,'queued',?,?,?)",
                run_id, session_id, message.text,
                json.dumps(message.context, ensure_ascii=False) if message.context else None,
                message.idempotency_key)
            await self.events.emit(run_id, session_id, "run.queued", {"position": cnt["c"] + 1})
        s = self._s(session_id)
        s.queue.append({"run_id": run_id, "text": message.text, "context": message.context})
        if not s.worker or s.worker.done():
            s.worker = asyncio.create_task(self._worker(session_id))
        return 202, {"run_id": run_id}

    async def drain(self) -> None:
        """Wait until every run has finished (tests, shutdown)."""
        while True:
            tasks = [s.worker for s in self.sessions.values() if s.worker and not s.worker.done()]
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        for s in self.sessions.values():
            s.queue.clear()
            for t in (s.current, s.worker):
                if t and not t.done():
                    t.cancel()
        await asyncio.gather(*[t for s in self.sessions.values() for t in (s.current, s.worker) if t],
                             return_exceptions=True)

    async def interrupt_stale(self) -> None:
        """At startup, anything still `running` belonged to a dead process."""
        rows = await db.fetchall(self.agent.conn, "SELECT run_id,session_id FROM runs WHERE status='running'")
        for r in rows:
            async with db.tx(self.agent.conn):
                await db.run(self.agent.conn, "UPDATE runs SET status='interrupted', finished_at=? WHERE run_id=?",
                             clock.now(), r["run_id"])
                await self.events.emit(r["run_id"], r["session_id"], "run.interrupted", {})

    async def recover_queued(self) -> None:
        """Runs left `queued` by a previous process restart get their workers back."""
        rows = await db.fetchall(self.agent.conn, "SELECT DISTINCT session_id FROM runs WHERE status='queued'")
        for r in rows:
            sid = r["session_id"]
            qrows = await db.fetchall(
                self.agent.conn,
                "SELECT run_id,input_text,context_json FROM runs WHERE session_id=? AND status='queued' ORDER BY rowid",
                (sid,))
            s = self._s(sid)
            s.queue = [{"run_id": q["run_id"], "text": q["input_text"],
                        "context": json.loads(q["context_json"]) if q["context_json"] else None}
                       for q in qrows]
            if s.queue and (not s.worker or s.worker.done()):
                s.worker = asyncio.create_task(self._worker(sid))

    # --- internals --------------------------------------------------------------

    async def _worker(self, session_id: str) -> None:
        s = self._s(session_id)
        while s.queue:
            item = s.queue.pop(0)
            run_id = item["run_id"]
            async with db.tx(self.agent.conn):
                claimed = await db.run(
                    self.agent.conn, "UPDATE runs SET status='running', started_at=? WHERE run_id=? AND status='queued'",
                    clock.now(), run_id)
                # run.started is emitted later, from _execute's on_start, only after
                # the tool plane handshake succeeds (docs/07 §5.2: auth lost at
                # tools_list => run.authorization_lost with no run.started).
            if not claimed:
                continue
            s.current = asyncio.create_task(self._execute(session_id, item))
            try:
                await s.current
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            except Exception:
                log.exception("run %s worker error", run_id)
            s.current = None

    async def _heartbeat(self, run_id: str, session_id: str) -> None:
        """Liveness beacon while the run executes (docs/07 §4.1/§4.2)."""
        interval = self.agent.s.heartbeat_interval
        while interval > 0:
            await asyncio.sleep(interval)
            # status check + emit share one tx so a terminal event can never be
            # followed by a late heartbeat for the same run.
            async with db.tx(self.agent.conn):
                row = await db.fetchone(self.agent.conn,
                                        "SELECT status FROM runs WHERE run_id=?", (run_id,))
                if not row or row["status"] != "running":
                    return
                await self.events.emit(run_id, session_id, "run.heartbeat", {})

    async def _execute(self, session_id: str, item: dict) -> None:
        agent = self.agent
        run_id, text, context = item["run_id"], item["text"], item["context"]
        status, error, reply = "succeeded", None, None
        auth_stage = "tool_call"
        auth_required_system: str | None = None
        hb: asyncio.Task | None = None
        usage = RunUsage()  # attached to the terminal event (docs/05 §12.4)

        async def on_start() -> None:
            nonlocal hb
            async with db.tx(agent.conn):
                await self.events.emit(run_id, session_id, "run.started", {})
            hb = asyncio.create_task(self._heartbeat(run_id, session_id))

        try:
            async with asyncio.timeout(agent.s.run_timeout):
                reply = await run_tools_loop(agent, session_id, run_id, text, context, on_start=on_start,
                                             usage=usage)
            if reply == STEP_LIMIT_TEXT:
                status, error = "failed", "step_limit"
        except asyncio.CancelledError:
            status = "cancelled"
        except TimeoutError:
            status, error = "failed", "timeout"
        except MCPAuthorizationLost as e:
            # deterministic path: no raw error to the model; the control plane
            # turns run.authorization_lost into a reauth prompt (docs/05 §5.4)
            auth_stage = getattr(e, "stage", "tool_call")
            status, error = "failed", "authorization_lost"
        except MCPAuthorizationRequired as e:
            # system never bound: the control plane turns run.authorization_required
            # into an on-demand bind link (docs/10 §7)
            auth_required_system = e.system
            status, error = "failed", "authorization_required"
        except MCPError:
            status, error = "failed", "mcp_unavailable"
        except LLMError as e:
            status, error = "failed", f"llm:{e}"
        except Exception as e:
            status, error = "failed", f"error:{type(e).__name__}"
        finally:
            if hb is not None:
                hb.cancel()

        async with db.tx(agent.conn):
            await db.run(agent.conn, "UPDATE runs SET status=?, finished_at=?, error=? WHERE run_id=?",
                         status, clock.now(), error, run_id)
            if status == "succeeded" and reply is not None:
                await self.events.emit(run_id, session_id, "message.completed",
                                       {"message": {"type": "text", "text": reply}, "context": context})
                await self.events.emit(run_id, session_id, "run.succeeded", {"usage": usage.to_dict()})
            elif status == "failed":
                if error == "authorization_lost":
                    await self.events.emit(run_id, session_id, "run.authorization_lost",
                                           {"stage": auth_stage, "context": context, "usage": usage.to_dict()})
                elif error == "authorization_required":
                    await self.events.emit(run_id, session_id, "run.authorization_required",
                                           {"system": auth_required_system, "context": context,
                                            "usage": usage.to_dict()})
                else:
                    await self.events.emit(run_id, session_id, "run.failed",
                                           {"error": {"code": error, "message": _fail_text(error)},
                                            "context": context, "usage": usage.to_dict()})
            elif status == "cancelled":
                await self.events.emit(run_id, session_id, "run.cancelled", {"usage": usage.to_dict()})

        if status in ("succeeded", "failed"):
            await agent.session.append(session_id, "user", text, run_id)
            if reply is not None:
                await agent.session.append(session_id, "assistant", reply, run_id)
            try:
                await agent.session.maybe_compact(session_id, agent.llm)
            except Exception:
                pass
