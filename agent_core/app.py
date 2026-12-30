import json
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from agent_core import db
from agent_core.config import Settings
from agent_core.core import Agent
from agent_core.jobs.webhook import router as job_webhook_router
from common.errors import ApiError, install_error_handlers
from common.models import AgentMessageIn


async def _bearer(request: Request) -> None:
    agent: Agent = request.app.state.agent
    auth = request.headers.get("Authorization", "")
    if auth != f"Bearer {agent.s.k_to_agent}":
        raise ApiError(401, "unauthorized", "invalid or missing bearer token")


command = APIRouter(dependencies=[Depends(_bearer)])


def create_app(settings: Settings | None = None, agent: Agent | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    async def _lifespan(app: FastAPI):
        a = agent or await Agent.create(settings)
        app.state.agent = a
        await a.start()
        try:
            yield
        finally:
            await a.stop()

    app = FastAPI(lifespan=_lifespan)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @command.post("/sessions/{session_id}/messages", status_code=202)
    async def post_message(request: Request, session_id: str, message: AgentMessageIn):
        a: Agent = request.app.state.agent
        status, body = await a.runs.submit(session_id, message)
        return JSONResponse(status_code=status, content=body)

    @command.get("/sessions/{session_id}")
    async def get_session(request: Request, session_id: str):
        a: Agent = request.app.state.agent
        row = await db.fetchone(a.conn, "SELECT summary, created_at FROM sessions WHERE session_id=?", (session_id,))
        if not row:
            raise ApiError(404, "not_found", "session not found")
        count = await db.fetchone(a.conn, "SELECT COUNT(*) c FROM session_messages WHERE session_id=?", (session_id,))
        last = await db.fetchone(a.conn, "SELECT run_id, status FROM runs WHERE session_id=? ORDER BY rowid DESC LIMIT 1", (session_id,))
        return {
            "session_id": session_id,
            "summary": row["summary"],
            "message_count": count["c"],
            "last_run": dict(last) if last else None,
        }

    @command.delete("/sessions/{session_id}")
    async def delete_session(request: Request, session_id: str):
        a: Agent = request.app.state.agent
        active = await db.fetchone(a.conn, "SELECT COUNT(*) c FROM runs WHERE session_id=? AND status IN ('queued','running')", (session_id,))
        if active["c"]:
            raise ApiError(409, "run_active", "session has queued or running runs",
                           {"hint": "wait for the run to finish or call /stop once available"})
        run_ids = [r["run_id"] for r in await db.fetchall(a.conn, "SELECT run_id FROM runs WHERE session_id=?", (session_id,))]
        async with db.tx(a.conn) as conn:
            await db.run(conn, "DELETE FROM session_messages WHERE session_id=?", (session_id,))
            await db.run(conn, "DELETE FROM sessions WHERE session_id=?", (session_id,))
            if run_ids:
                marks = ",".join("?" * len(run_ids))
                await db.run(conn, f"DELETE FROM run_events WHERE run_id IN ({marks})", tuple(run_ids))
                await db.run(conn, f"DELETE FROM event_outbox WHERE run_id IN ({marks})", tuple(run_ids))
                await db.run(conn, f"DELETE FROM runs WHERE run_id IN ({marks})", tuple(run_ids))
        return {"ok": True}

    @command.get("/runs/{run_id}")
    async def get_run(request: Request, run_id: str):
        a: Agent = request.app.state.agent
        row = await db.fetchone(a.conn, "SELECT * FROM runs WHERE run_id=?", (run_id,))
        if not row:
            raise ApiError(404, "not_found", "run not found")
        out = dict(row)
        out["context"] = json.loads(out.pop("context_json", "{}") or "{}")
        return out

    @command.get("/runs/{run_id}/events")
    async def get_run_events(request: Request, run_id: str, after_seq: int = 0):
        a: Agent = request.app.state.agent
        events = await a.runs.events.replay(run_id, after_seq)
        return {"events": events}

    app.include_router(command)
    # Job status webhooks (docs/12 §7.4): external job servers authenticate
    # with per-server secrets, not the agent bearer token, so this router is
    # mounted separately from `command`.
    app.include_router(job_webhook_router)
    app.state.agent = agent  # may be replaced by lifespan
    install_error_handlers(app)
    return app


def app_factory():
    return create_app()
