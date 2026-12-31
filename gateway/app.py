"""Connection module FastAPI app (docs/02 §2.3, port 8002)."""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from common.errors import install_error_handlers

from gateway import db
from gateway.adapters.feishu.adapter import FeishuAdapter
from gateway.adapters.simple_chat.adapter import SimpleChatAdapter
from gateway.adapters.simple_chat.routes import create_chat_router
from gateway.api import create_api_router
from gateway.config import Settings
from gateway.hub import GatewayHub

log = logging.getLogger("gateway")


def create_app(settings: Settings | None = None, hub: GatewayHub | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    owns_conn = hub is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal hub
        if hub is None:
            conn = await db.connect(settings.db_path)
            hub = GatewayHub(settings, conn)
        adapter = SimpleChatAdapter(hub.conn, max_text=settings.chat_max_text,
                                    tenant_id=settings.chat_tenant_id)
        hub.register(adapter)

        feishu = None
        if settings.feishu_app_id and settings.feishu_app_secret:
            feishu = FeishuAdapter(settings.feishu_app_id, settings.feishu_app_secret,
                                   tenant_id=settings.feishu_tenant_id)
            hub.register(feishu)
            await feishu.start()

        app.state.settings = settings
        app.state.hub = hub
        app.state.adapter = adapter
        app.state.feishu = feishu
        app.state.conn = hub.conn

        worker = None
        if settings.background:
            worker = asyncio.create_task(hub.back_outbox.run_forever())
        try:
            yield
        finally:
            if worker is not None:
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
            await hub.back_outbox.close()
            if owns_conn:
                await hub.conn.close()

    app = FastAPI(title="enterprise-agent gateway", lifespan=lifespan)
    app.state.settings = settings
    install_error_handlers(app)
    app.include_router(create_api_router(settings))
    app.include_router(create_chat_router(settings))

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    if settings.chat_static_dir:
        # Built web client, same-origin with the adapter API (docs/04 §4.4).
        # Mounted last so every API/WS route above wins.
        from fastapi.staticfiles import StaticFiles
        app.mount("/", StaticFiles(directory=settings.chat_static_dir, html=True), name="web")

    return app


def app_factory() -> FastAPI:
    """Uvicorn entry point: `uvicorn gateway.app:app_factory --factory`."""
    return create_app()