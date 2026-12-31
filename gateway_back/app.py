"""gateway_back app (docs/13, port 8004).

Business routing layer between gateway-front and the rest of the platform:
binding state machine, agent_user registry, sessions, usage quota, user-facing
outbox, inbound/inbox, agent-event consumers and reconcile.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from common.errors import install_error_handlers

from gateway_back import db
from gateway_back.api import create_api_router
from gateway_back.config import Settings
from gateway_back.hub import Hub

log = logging.getLogger("gateway_back")


def create_app(settings: Settings | None = None, hub: Hub | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    owns_conn = hub is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal hub
        if hub is None:
            conn = await db.connect(settings.db_path)
            hub = Hub(settings, conn)
        app.state.settings = settings
        app.state.hub = hub
        app.state.conn = hub.conn
        hub.start()
        try:
            yield
        finally:
            await hub.stop()

    app = FastAPI(title="gateway_back", lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(create_api_router(settings))

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    return app


app_factory = create_app