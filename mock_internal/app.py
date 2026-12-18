import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates

from common.errors import install_error_handlers
from mock_internal import db, users
from mock_internal.admin.routes import LoginRequired, login_required_handler
from mock_internal.admin.routes import router as admin_router
from mock_internal.approvals.api import router as approvals_router
from mock_internal.auth.oauth import router as oauth_router
from mock_internal.config import Settings
from mock_internal.docs.api import router as docs_router
from mock_internal.events.outbox import Worker
from mock_internal.seed import ensure_oauth_client

TEMPLATES = Path(__file__).parent / "admin" / "templates"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.init_db(settings.db_path)
        conn = await db.connect(settings.db_path)
        await ensure_oauth_client(conn, settings)
        await conn.close()
        worker = None
        if settings.worker_enabled:
            worker = Worker(settings)
            await worker.start()
        yield
        if worker:
            await worker.stop()

    app = FastAPI(title="mock_internal", lifespan=lifespan)
    app.state.settings = settings
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES))  # autoescape is on for .html
    install_error_handlers(app)
    app.add_exception_handler(LoginRequired, login_required_handler)
    for r in (oauth_router, users.router, approvals_router, docs_router, admin_router):
        app.include_router(r)
    return app


def app_factory() -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    return create_app()