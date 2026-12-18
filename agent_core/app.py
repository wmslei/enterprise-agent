from contextlib import asynccontextmanager

from fastapi import FastAPI

from agent_core import webhooks
from agent_core.config import Settings
from agent_core.core import Core
from agent_core.identity import bind_oauth
from common.errors import install_error_handlers


def create_app(settings: Settings | None = None, core: Core | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        c = core or await Core.create(settings or Settings.from_env())
        app.state.core = c
        await c.start()
        yield
        await c.stop()

    app = FastAPI(title="agent-core", lifespan=lifespan)
    if core is not None:  # injected core is ready immediately; otherwise lifespan builds it
        app.state.core = core
    install_error_handlers(app)
    app.include_router(webhooks.router)
    app.include_router(bind_oauth.router)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


def app_factory() -> FastAPI:
    return create_app()
