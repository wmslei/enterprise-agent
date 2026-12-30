import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates

from common.errors import install_error_handlers
from mock_internal import db
from mock_internal.admin.routes import LoginRequired, login_required_handler
from mock_internal.admin.routes import router as admin_router
from mock_internal.approvals.api import router as approvals_router
from mock_internal.auth.oauth import build_router as build_oauth_router
from mock_internal.config import SYSTEMS, Settings
from mock_internal.hr.api import build_router as build_hr_router
from mock_internal.seed import ensure_oauth_clients
from mock_internal.users import build_router as build_users_router
from mock_internal.docs.api import router as docs_router
from mock_internal.tasks.api import router as tasks_router
from mock_internal.events.outbox import Worker

TEMPLATES = Path(__file__).parent / "admin" / "templates"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.init_db(settings.db_path)
        conn = await db.connect(settings.db_path)
        await ensure_oauth_clients(conn, settings)
        await conn.close()
        worker = None
        if settings.worker_enabled:
            worker = Worker(settings)
            await worker.start()
        task_worker = None
        if settings.worker_enabled and settings.jobs_webhook_url:
            from mock_internal.tasks.callbacks import Worker as TaskCallbackWorker
            task_worker = TaskCallbackWorker(settings)
            await task_worker.start()
        yield
        if task_worker:
            await task_worker.stop()
        if worker:
            await worker.stop()

    app = FastAPI(title="mock_internal", lifespan=lifespan)
    app.state.settings = settings
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES))  # autoescape is on for .html
    install_error_handlers(app)
    app.add_exception_handler(LoginRequired, login_required_handler)
    # OA: login/oauth + approvals/docs + admin UI, all under /oa except the admin pages (docs/10 §4.3)
    app.include_router(build_oauth_router("oa"), prefix="/oa")
    app.include_router(build_users_router("oa"), prefix="/oa")
    app.include_router(approvals_router, prefix="/oa")
    app.include_router(docs_router, prefix="/oa")
    app.include_router(tasks_router, prefix="/oa")
    # HR: login/oauth + employee read API under /hr (no admin UI in v1)
    app.include_router(build_oauth_router("hr"), prefix="/hr")
    app.include_router(build_users_router("hr"), prefix="/hr")
    app.include_router(build_hr_router("hr"), prefix="/hr")
    app.include_router(admin_router)
    return app


def app_factory() -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    return create_app()
