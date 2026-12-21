from contextlib import asynccontextmanager

from fastapi import FastAPI

from control_plane import webhooks
from control_plane.config import Settings
from control_plane.hub import Hub
from control_plane.identity import bind_oauth
from control_plane.mcp_server.router import router as mcp_router
from common.errors import install_error_handlers


def create_app(settings: Settings | None = None, hub: Hub | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        h = hub or await Hub.create(settings or Settings.from_env())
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

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


def app_factory() -> FastAPI:
    return create_app()