from contextlib import asynccontextmanager

from fastapi import FastAPI

from agent_core import webhooks
from agent_core.config import Settings
from agent_core.core import Core
from agent_core.identity import bind_oauth
from common.errors import install_error_handlers


def create_app(settings: Settings | None = None, core: Core | None = None) -> FastAPI:
    core = core or Core(settings or Settings.from_env())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await core.start()
        yield
        await core.stop()

    app = FastAPI(title="agent-core", lifespan=lifespan)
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
