"""JobManager (docs/12 §8.1): background lifecycle for external jobs.

A single polling worker mirrors RunManager's claim-based shape: it scans
status='running' external jobs, polls the panel (pull-only, §7), applies the
idempotent completion transition (§6.2: only running → terminal enqueues) and
hands finished jobs to the re-entry channel (§6). Builtin kinds (subagent)
are driven by run terminal events instead of polling — they arrive with the
subagent increment.

Poll failure is not job failure (§8.1): transport/5xx errors burn a
consecutive-error budget; authorization errors are terminal without delivery
(§6.3: the user has no channel to receive anything).
"""

import asyncio
import json
import logging
from typing import TYPE_CHECKING

from agent_core import db
from agent_core.jobs.client import JobClient, JobError
from agent_core.mcp.host import MCPAuthorizationLost, MCPAuthorizationRequired
from common import clock

if TYPE_CHECKING:
    from agent_core.tools.registry import Tool

log = logging.getLogger("agent_core")


class JobManager:
    def __init__(self, agent):
        self.agent = agent
        self._task: asyncio.Task | None = None

    def client_for(self, server: str | None) -> JobClient | None:
        """Per-server job client from the registry (docs/12 §7.1). Built fresh
        each call (no I/O) so a registry refresh is picked up immediately;
        None when the server is not (or no longer) configured."""
        if not server:
            return None
        for cfg in self.agent.job_plane.servers:
            if cfg.name == server:
                return JobClient(self.agent.http, cfg.url, cfg.token)
        return None

    def _mode_for(self, server: str | None) -> str:
        """Registry mode of a job's server (docs/12 §7.4). Unknown servers
        degrade to 'poll' — their client_for is None, which the poll path
        already handles as server_unconfigured."""
        for cfg in self.agent.job_plane.servers:
            if cfg.name == server:
                return cfg.mode
        return "poll"

    async def discover_kinds(self, session_id: str, run_id: str,
                             agent_user_id: str | None = None,
                             tenant_id: str | None = None) -> list[dict]:
        """Per-run job-kind discovery across every configured job server
        (docs/12 §7.3, §8.3).

        A capability catalog: a server's availability problems degrade to
        skipping that server (the model simply loses its kinds for this run),
        while authorization failures propagate exactly like the MCP tool
        plane's — the run fails deterministically (§7.5). All servers are
        queried in parallel; each descriptor is tagged with its `server` so
        create_job can namespace it (job__<server>__<kind>) and route the
        submit back to the owning server.
        """
        servers = self.agent.job_plane.servers
        if not servers:
            return []

        async def _one(cfg):
            client = self.client_for(cfg.name)
            if client is None:
                return []
            try:
                kinds = await client.kinds(session_id, run_id, agent_user_id, tenant_id=tenant_id)
            except (MCPAuthorizationLost, MCPAuthorizationRequired):
                raise
            except Exception:
                log.warning("job kinds discovery failed for server %r; its kinds are unavailable "
                            "for this run", cfg.name, exc_info=True)
                return []
            return [{**k, "server": cfg.name} for k in kinds if k.get("kind")]

        results = await asyncio.gather(*(_one(c) for c in servers), return_exceptions=True)
        out: list[dict] = []
        for r in results:
            if isinstance(r, BaseException):
                raise r  # authorization failure: fail the run, like the MCP tool plane (§7.5)
            out.extend(r)
        return out

    async def create_job_tool(self, session_id: str, run_id: str,
                              agent_user_id: str | None = None,
                              tenant_id: str | None = None) -> "Tool":
        """The single seam the run loop uses: discover job kinds and build
        this run's create_job tool in one call (docs/12 §8.3). The loop sees
        only the finished Tool — never the kinds — so discovery, namespacing
        and kind→server routing all stay inside the jobs module."""
        from agent_core.jobs.tools import build_create_job
        discovered = await self.discover_kinds(session_id, run_id, agent_user_id,
                                               tenant_id=tenant_id)
        return build_create_job(self.agent, session_id, discovered, agent_user_id,
                                tenant_id=tenant_id)

    async def start(self) -> None:
        # Clients are built per server on demand (client_for), so there is no
        # single client to wire here; an empty job plane simply polls nothing.
        # pull-only recovery (§8.1): running external jobs need no reconciliation
        # with anything outside — the first poll pass picks them up as-is.
        if self.agent.s.background:
            self._task = asyncio.create_task(self._run_forever())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _run_forever(self) -> None:
        while True:
            try:
                await self.poll_pass()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("job poll pass error")
            await asyncio.sleep(self.agent.s.job_poll_interval)

    async def poll_pass(self) -> None:
        rows = await db.fetchall(self.agent.conn,
                                 "SELECT * FROM jobs WHERE status='running' AND out_job_id IS NOT NULL")
        for row in rows:
            await self._poll_one(dict(row))

    async def _poll_one(self, job: dict) -> None:
        s = self.agent.s
        mode = self._mode_for(job["server"])
        if clock.now() - job["created_at"] > s.job_max_poll_duration:
            # Safety net for both modes: a webhook that never arrives (or a
            # poll that keeps failing past the budget) must not hang forever.
            if mode == "webhook":
                await self._fail(job, "webhook_timeout", "回调超时，任务状态未知")
            else:
                await self._fail(job, "poll_timeout", "轮询超时，任务状态未知")
            return
        if mode == "webhook":
            return  # status arrives via POST /webhook/jobs/<server> (§7.4)
        client = self.client_for(job["server"])
        if client is None:  # server removed from the registry while the job ran
            await self._note_error(job, JobError(0, "server_unconfigured",
                                                 f"job server {job['server']!r} not in registry"))
            return
        try:
            body = await client.status(job["session_id"], job["origin_run_id"],
                                       job["kind"], job["out_job_id"],
                                       agent_user_id=job.get("agent_user_id"))
        except (MCPAuthorizationLost, MCPAuthorizationRequired) as e:
            # §6.3: user lost (or never had) authorization — terminal, no delivery;
            # after re-binding the user simply starts a new job.
            await self._fail(job, "authorization", f"授权失效：{type(e).__name__}", deliver=False)
            return
        except JobError as e:
            await self._note_error(job, e)
            return
        echo = body.get("job_id")
        if echo is not None and echo != job["job_id"]:
            # The server echoed a different correlation id than the one we
            # submitted: applying this status would write one job's result
            # onto another — refuse and burn the error budget instead.
            await self._note_error(job, JobError(
                0, "job_id_mismatch", f"status echo {echo!r} != local job id {job['job_id']!r}"))
            return
        if job["consecutive_errors"]:
            await db.run(self.agent.conn,
                         "UPDATE jobs SET consecutive_errors=0, updated_at=? WHERE job_id=?",
                         clock.now(), job["job_id"])
        status = body.get("status")
        if status == "succeeded":
            await self._succeed(job, body.get("result"))
        elif status == "failed":
            await self._fail(job, body.get("error") or "failed", body.get("error") or "任务失败")
        # "running" → nothing to do this pass

    # --- budgets ------------------------------------------------------------------

    async def _note_error(self, job: dict, e: JobError) -> None:
        n = job["consecutive_errors"] + 1
        if n >= self.agent.s.job_max_consecutive_errors:
            await self._fail(job, "poll_errors", f"连续 {n} 次轮询失败")
            return
        await db.run(self.agent.conn,
                     "UPDATE jobs SET consecutive_errors=?, updated_at=? WHERE job_id=? AND status='running'",
                     n, clock.now(), job["job_id"])

    # --- builtin kinds (docs/12 §8.4) ------------------------------------------------

    async def complete_detached(self, job_id: str, *, result=None, error: str | None = None,
                                message: str | None = None, deliver: bool = True) -> None:
        """Terminal transition for a builtin subagent job.

        Driven by the detached run's terminal state instead of polling: the
        conditional update in _succeed/_fail keeps it idempotent, delivery
        rides the same re-entry channel as external jobs (§6), and the
        concurrency budget is refilled afterwards (§8.4).
        """
        from agent_core.jobs import builtin
        job = await db.fetchone(self.agent.conn, "SELECT * FROM jobs WHERE job_id=?", (job_id,))
        if job is None:
            return
        job = dict(job)
        if error is not None:
            await self._fail(job, error, message or error, deliver=deliver)
        else:
            await self._succeed(job, result)
        await builtin.try_dispatch(self.agent)

    async def recover(self) -> None:
        """Restart recovery for builtin subagent jobs (docs/12 §8.4, §11).

        A subagent job's run died with the process: fail it as 'interrupted'
        and deliver the failure notice as usual — a subagent's side effects
        are not idempotent, so it is never resumed. External kinds need no
        recovery here: polling resumes from the jobs table (pull-only, §8.1).
        Must run BEFORE recover_queued, which would otherwise re-queue the
        orphaned runs.
        """
        conn = self.agent.conn
        rows = await db.fetchall(
            conn, "SELECT * FROM jobs WHERE kind='subagent' AND status IN ('submitted','running')")
        for row in rows:
            job = dict(row)
            async with db.tx(conn):
                orphans = await db.fetchall(
                    conn, "SELECT run_id,session_id FROM runs WHERE origin_job_id=? "
                          "AND status IN ('queued','running')", (job["job_id"],))
                for r in orphans:
                    n = await db.run(
                        conn, "UPDATE runs SET status='interrupted', finished_at=? "
                              "WHERE run_id=? AND status IN ('queued','running')",
                        clock.now(), r["run_id"])
                    if n == 1:
                        await self.agent.events.emit(r["run_id"], r["session_id"], "run.interrupted", {})
                n = await db.run(
                    conn, "UPDATE jobs SET status='failed', error='interrupted', completed_at=?, "
                          "updated_at=? WHERE job_id=? AND status IN ('submitted','running')",
                    clock.now(), clock.now(), job["job_id"])
                if n != 1:
                    continue
                await self._deliver(job, f"job {job['kind']} {job['job_id']} 已失败：进程重启，任务已终止")

    # --- terminal transitions (§6.2 idempotent: rowcount=1 gates delivery) --------

    async def apply_callback(self, job: dict, status: str, body: dict) -> None:
        """Apply a webhook callback to a running job (docs/12 §7.4).

        The terminal transitions are the same conditional updates the poll
        path uses, so a replayed or late callback (job already terminal)
        changes nothing and never double-delivers. 'running' is a no-op.
        """
        if status == "succeeded":
            await self._succeed(job, body.get("result"))
        elif status == "failed":
            err = body.get("error") or "failed"
            await self._fail(job, err, err)

    async def _succeed(self, job: dict, result) -> None:
        now = clock.now()
        async with db.tx(self.agent.conn):
            n = await db.run(self.agent.conn,
                             "UPDATE jobs SET status='succeeded', result_json=?, completed_at=?, "
                             "updated_at=? WHERE job_id=? AND status='running'",
                             json.dumps(result, ensure_ascii=False) if result is not None else None,
                             now, now, job["job_id"])
            if n != 1:
                return  # somebody else already completed it
            await self._deliver(job, f"job {job['kind']} {job['job_id']} 已完成，结果：{_fmt(result)}")

    async def _fail(self, job: dict, error: str, message: str, *, deliver: bool = True) -> None:
        now = clock.now()
        async with db.tx(self.agent.conn):
            n = await db.run(self.agent.conn,
                             "UPDATE jobs SET status='failed', error=?, completed_at=?, updated_at=? "
                             "WHERE job_id=? AND status='running'",
                             error, now, now, job["job_id"])
            if n != 1:
                return
            if deliver:
                await self._deliver(job, f"job {job['kind']} {job['job_id']} 已失败：{message or error}")

    async def _deliver(self, job: dict, text: str) -> None:
        """Re-entry channel (§6): the delivery run reuses the origin run's
        context so the reply reaches the same conversation."""
        origin = await db.fetchone(self.agent.conn,
                                   "SELECT context_json FROM runs WHERE run_id=?",
                                   (job["origin_run_id"],))
        context = json.loads(origin["context_json"]) if origin and origin["context_json"] else None
        await self.agent.runs.enqueue_job_completion(
            job["session_id"], text, context,
            idempotency_key=f"job-{job['job_id']}-done", origin_job_id=job["job_id"])


def _fmt(result) -> str:
    if result is None:
        return "（无结果内容）"
    return json.dumps(result, ensure_ascii=False)