from contextlib import asynccontextmanager

from fastapi import FastAPI

from control_plane import webhooks
from control_plane.config import Settings
from control_plane.hub import Hub
from control_plane.identity import bind_oauth
from control_plane.jobs.registry import JOB_KINDS
from control_plane.jobs.router import router as jobs_router
from control_plane.mcp_server.router import router as mcp_router
from control_plane.mcp_server.tools import build_tools
from common.errors import install_error_handlers


def _check_tool_systems(settings: Settings) -> None:
    """Fail fast at startup (docs/10 §3/§8, docs/12 §7): every system declared by
    a tool or a job kind must be registered in OAUTH_SYSTEMS_JSON, otherwise it
    would only fail at call time with a confusing bind prompt."""
    declared = {t.system for t in build_tools()} | {k.system for k in JOB_KINDS}
    missing = sorted(declared - settings.systems.keys())
    if missing:
        raise ValueError(f"tools/job kinds declare systems missing from OAUTH_SYSTEMS_JSON: {', '.join(missing)}")


def create_app(settings: Settings | None = None, hub: Hub | None = None) -> FastAPI:
    if hub is not None:
        _check_tool_systems(hub.s)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if hub is not None:
            h = hub
        else:
            s = settings or Settings.from_env()
            _check_tool_systems(s)
            h = await Hub.create(s)
        app.state.hub = h
        await h.start()
        yield
        await h.stop()

    app = FastAPI(title="control-plane", lifespan=lifespan)
    if hub is not None:  # injected hub is ready immediately; otherwise lifespan builds it
        app.state.hub = hub
    install_error_handlers(app)
    app.include_router(webhooks.router)
    app.include_router(bind_oauth.router)
    app.include_router(mcp_router)
    app.include_router(jobs_router)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


def app_factory() -> FastAPI:
    return create_app()