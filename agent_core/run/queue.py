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

# docs/12 §6.3: job-completion runs bypass queue_max but never a flood cap.
JOB_ENQUEUE_CAP = 100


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
        self.detached: set[asyncio.Task] = set()  # subagent runs (docs/12 §8.4)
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
        # agent_user_id travels inside runs.context_json (docs/13 §5.2): agent_core
        # never reads it, it only carries the identity through to the tool planes.
        context = dict(message.context) if message.context else {}
        if message.agent_user_id:
            context["agent_user_id"] = message.agent_user_id
        if message.tenant_id:  # docs/14 T1: same pass-through as agent_user_id -> X-Tenant-Id
            context["tenant_id"] = message.tenant_id
        async with db.tx(conn):
            await db.run(
                conn,
                "INSERT INTO runs(run_id,session_id,status,input_text,context_json,idempotency_key) "
                "VALUES(?,?,'queued',?,?,?)",
                run_id, session_id, message.text,
                json.dumps(context, ensure_ascii=False) if context else None,
                message.idempotency_key)
            await self.events.emit(run_id, session_id, "run.queued", {"position": cnt["c"] + 1})
        s = self._s(session_id)
        s.queue.append({"run_id": run_id, "text": message.text, "context": context or None})
        if not s.worker or s.worker.done():
            s.worker = asyncio.create_task(self._worker(session_id))
        return 202, {"run_id": run_id}

    async def enqueue_job_completion(self, session_id: str, text: str, context: dict | None,
                                     *, idempotency_key: str, origin_job_id: str) -> bool:
        """Re-entry channel for finished jobs (docs/12 §6).

        The job mechanism — not the user — creates the run, so queue_max is
        bypassed (a delivery that can never enqueue would wedge the job) and
        the run records origin_job_id. Returns False when the session is gone
        or the flood cap is hit; the caller keeps the job terminal either way.
        """
        conn = self.agent.conn
        row = await db.fetchone(conn, "SELECT run_id FROM runs WHERE idempotency_key=?",
                                (idempotency_key,))
        if row:  # duplicate delivery attempt — already enqueued once
            return True
        session = await db.fetchone(conn, "SELECT session_id FROM sessions WHERE session_id=?",
                                    (session_id,))
        if session is None:  # §6.3: session deleted/gone — job stays terminal, no run
            log.warning("job %s delivery dropped: session %s gone", origin_job_id, session_id)
            return False
        cnt = await db.fetchone(conn, "SELECT COUNT(*) AS c FROM runs WHERE session_id=? AND status='queued'",
                                (session_id,))
        if cnt["c"] >= JOB_ENQUEUE_CAP:
            log.warning("job %s delivery dropped: session %s queued at cap %d",
                        origin_job_id, session_id, JOB_ENQUEUE_CAP)
            return False
        run_id = new_id("run")
        async with db.tx(conn):
            await db.run(conn,
                         "INSERT INTO runs(run_id,session_id,status,input_text,context_json,"
                         "idempotency_key,origin_job_id) VALUES(?,?,'queued',?,?,?,?)",
                         run_id, session_id, text,
                         json.dumps(context, ensure_ascii=False) if context else None,
                         idempotency_key, origin_job_id)
            await self.events.emit(run_id, session_id, "run.queued", {"position": cnt["c"] + 1})
        s = self._s(session_id)
        s.queue.append({"run_id": run_id, "text": text, "context": context})
        if not s.worker or s.worker.done():
            s.worker = asyncio.create_task(self._worker(session_id))
        return True

    async def enqueue_detached(self, session_id: str, *, origin_job_id: str, text: str,
                               profile: str) -> None:
        """Start a detached subagent run (docs/12 §8.4).

        Internal work run: no session-queue slot (the session keeps accepting
        user messages while it runs), no run.queued event, and its terminal
        state drives the job transition instead of emitting message.completed.
        """
        conn = self.agent.conn
        run_id = new_id("run")
        await db.run(conn,
                     "INSERT INTO runs(run_id,session_id,status,input_text,origin_job_id) "
                     "VALUES(?,?,'queued',?,?)",
                     run_id, session_id, text, origin_job_id)
        claimed = await db.run(
            conn, "UPDATE runs SET status='running', started_at=? WHERE run_id=? AND status='queued'",
            clock.now(), run_id)
        if claimed != 1:
            return  # a concurrent recovery stole the claim; skip
        task = asyncio.create_task(self._execute(session_id, {
            "run_id": run_id, "text": text, "context": None,
            "job_id": origin_job_id, "profile": profile}))
        self.detached.add(task)
        task.add_done_callback(self.detached.discard)

    async def drain(self) -> None:
        """Wait until every run has finished (tests, shutdown)."""
        while True:
            tasks = [s.worker for s in self.sessions.values() if s.worker and not s.worker.done()]
            tasks += [t for t in self.detached if not t.done()]
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        for s in self.sessions.values():
            s.queue.clear()
            for t in (s.current, s.worker):
                if t and not t.done():
                    t.cancel()
        for t in list(self.detached):
            if not t.done():
                t.cancel()
        await asyncio.gather(
            *[t for s in self.sessions.values() for t in (s.current, s.worker) if t],
            *list(self.detached), return_exceptions=True)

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
        job_id = item.get("job_id")  # set => detached subagent run (docs/12 §8.4)
        status, error, reply = "succeeded", None, None
        auth_stage = "tool_call"
        auth_required_data: dict | None = None
        auth_lost_data: dict | None = None
        hb: asyncio.Task | None = None
        usage = RunUsage()  # attached to the terminal event (docs/05 §12.4)
        subagent = None
        agent_user_id = (context or {}).get("agent_user_id")  # docs/13 §5.2 pass-through
        tenant_id = (context or {}).get("tenant_id")  # docs/14 T1 pass-through
        if job_id is not None:
            from agent_core.subagent import PROFILES, SubagentSpec
            profile = PROFILES.get(item.get("profile") or "worker") or PROFILES["worker"]
            subagent = SubagentSpec(profile=profile)
            if not agent_user_id or not tenant_id:
                # detached runs carry no context; the identity lives on the jobs row
                jrow = await db.fetchone(agent.conn,
                                         "SELECT agent_user_id, tenant_id FROM jobs WHERE job_id=?",
                                         (job_id,))
                if jrow:
                    agent_user_id = agent_user_id or jrow["agent_user_id"]
                    tenant_id = tenant_id or jrow["tenant_id"]

        async def on_start() -> None:
            nonlocal hb
            async with db.tx(agent.conn):
                await self.events.emit(run_id, session_id, "run.started", {})
            hb = asyncio.create_task(self._heartbeat(run_id, session_id))

        if job_id is None:
            # Persist the user turn before the loop: tool turns persisted
            # during the run must land after it, or replay order breaks
            # (docs/05 §3). Cancelled/failed runs keep the user turn too.
            await agent.session.append(session_id, "user", text, run_id)

        try:
            # detached subagents get their own, longer budget (§8.4)
            async with asyncio.timeout(agent.s.subagent_timeout if job_id else agent.s.run_timeout):
                reply = await run_tools_loop(agent, session_id, run_id, text, context, on_start=on_start,
                                             usage=usage, subagent=subagent,
                                             agent_user_id=agent_user_id, tenant_id=tenant_id)
            if reply == STEP_LIMIT_TEXT:
                status, error = "failed", "step_limit"
        except asyncio.CancelledError:
            status = "cancelled"
        except TimeoutError:
            status, error = "failed", "timeout"
        except MCPAuthorizationLost as e:
            # deterministic path: no raw error to the model; the control plane
            # turns run.authorization_lost into a reauth prompt (docs/05 §5.4).
            # The panel's gate payload (reauth link, ...) rides panel_data.
            auth_stage = getattr(e, "stage", "tool_call")
            auth_lost_data = getattr(e, "data", None) or None
            status, error = "failed", "authorization_lost"
        except MCPAuthorizationRequired as e:
            # authorization gate hit: the control plane turns
            # run.authorization_required into an on-demand bind link (docs/10 §7).
            # The panel's gate payload is relayed verbatim — agent_core never
            # interprets it (system isolation).
            auth_required_data = e.data
            status, error = "failed", "authorization_required"
        except MCPError:
            status, error = "failed", "mcp_unavailable"
        except LLMError as e:
            status, error = "failed", f"llm:{e}"
        except Exception as e:
            log.exception("run %s failed with unexpected error", run_id)
            status, error = "failed", f"error:{type(e).__name__}"
        finally:
            if hb is not None:
                hb.cancel()

        async with db.tx(agent.conn):
            await db.run(agent.conn, "UPDATE runs SET status=?, finished_at=?, error=? WHERE run_id=?",
                         status, clock.now(), error, run_id)
            if status == "succeeded" and reply is not None:
                if job_id is None:
                    # subagent replies reach the user only through the job's
                    # delivery run — never a direct message (§8.4)
                    await self.events.emit(run_id, session_id, "message.completed",
                                           {"message": {"type": "text", "text": reply}, "context": context})
                await self.events.emit(run_id, session_id, "run.succeeded", {"usage": usage.to_dict()})
            elif status == "failed":
                if error == "authorization_lost":
                    await self.events.emit(run_id, session_id, "run.authorization_lost",
                                           {"stage": auth_stage, "panel_data": auth_lost_data,
                                            "context": context, "usage": usage.to_dict()})
                elif error == "authorization_required":
                    await self.events.emit(run_id, session_id, "run.authorization_required",
                                           {"panel_data": auth_required_data, "context": context,
                                            "usage": usage.to_dict()})
                else:
                    await self.events.emit(run_id, session_id, "run.failed",
                                           {"error": {"code": error, "message": _fail_text(error)},
                                            "context": context, "usage": usage.to_dict()})
            elif status == "cancelled":
                await self.events.emit(run_id, session_id, "run.cancelled", {"usage": usage.to_dict()})

        if job_id is not None:
            # subagent task/reply must not pollute the main session history (§2.3);
            # the job transition below is this run's only side effect.
            await self._finish_subagent_job(item, status, error, reply)
            return
        if status in ("succeeded", "failed"):
            # the user turn was persisted at run start; only the reply lands here
            if reply is not None:
                await agent.session.append(session_id, "assistant", reply, run_id)
            try:
                await agent.session.maybe_compact(session_id, agent.llm)
            except Exception:
                pass

    async def _finish_subagent_job(self, item: dict, status: str, error: str | None,
                                   reply: str | None) -> None:
        """Terminal transition for a detached subagent job (docs/12 §8.4).

        Success: summary into the job result — the user learns of it only via
        the delivery run the JobManager enqueues. Failure: the job fails;
        authorization losses skip delivery (§6.3: the user has no channel).
        complete_detached refills the concurrency budget afterwards.
        """
        jobs = self.agent.jobs
        if status == "succeeded":
            await jobs.complete_detached(item["job_id"], result={"summary": reply})
        elif status == "cancelled":
            await jobs.complete_detached(item["job_id"], error="cancelled",
                                         message="任务已取消", deliver=False)
        else:
            deliver = error not in ("authorization_lost", "authorization_required")
            await jobs.complete_detached(item["job_id"], error=error or "failed",
                                         message=_fail_text(error), deliver=deliver)
