import logging
import os
import sys
from typing import AsyncGenerator
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request, Depends
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.templating import _TemplateResponse
from borgitory.models.database import User, async_session_maker
from borgitory.utils.template_paths import get_static_directory, get_template_directory
from borgitory.utils.security import get_or_generate_secret_key
from borgitory.utils.web_security import (
    CrossSiteRequestMiddleware,
    safe_redirect_target,
    trusted_origins_from_env,
)
from borgitory.models.database import init_db
from borgitory.services.notifications.apprise_catalog import get_apprise_catalog
from borgitory.api import (
    repositories,
    jobs,
    auth,
    schedules,
    cloud_sync,
    backups,
    notifications,
    debug,
    prune,
    repository_stats,
    repository_check_configs,
    shared,
    tabs,
    packages,
)
from borgitory.dependencies import (
    get_db,
    get_recovery_service_for_startup,
    get_package_restoration_service_for_startup,
    get_job_manager_singleton,
    get_scheduler_service_singleton,
)
from borgitory.utils.background_tasks import SHUTDOWN_CANCEL_TIMEOUT, background_tasks

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stdout,
)

logger = logging.getLogger(__name__)
logging.getLogger("apprise").setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    try:
        logger.info("Starting Borgitory application...")
        app.state.async_session_maker = async_session_maker
        from borgitory.config_module import DATA_DIR

        secret_key = get_or_generate_secret_key(DATA_DIR)
        os.environ["SECRET_KEY"] = secret_key
        logger.info("SECRET_KEY initialized")

        await init_db()

        try:
            catalog = get_apprise_catalog()
            logger.info(f"Loaded {len(catalog)} Apprise notification services")
        except Exception as e:
            logger.error(f"Failed to load Apprise notification services: {e}")

        try:
            async with async_session_maker() as session:
                restoration_service = get_package_restoration_service_for_startup()
                await restoration_service.restore_user_packages(session)
        except Exception as e:
            logger.error(f"Package restoration failed during startup: {e}")

        recovery_service = get_recovery_service_for_startup()
        await recovery_service.recover_stale_jobs()

        scheduler_service = get_scheduler_service_singleton()
        await scheduler_service.start()
        logger.info("Scheduler started")

        yield

        logger.info("Shutting down...")

        await scheduler_service.stop()

        # Only shut down the job manager if something created it
        if get_job_manager_singleton.cache_info().currsize:
            await get_job_manager_singleton().shutdown()
        await background_tasks.cancel_all(timeout=SHUTDOWN_CANCEL_TIMEOUT)
    except Exception as e:
        logger.error(f"Lifespan error: {e}")
        import traceback

        logger.error(f"Traceback: {traceback.format_exc()}")
        raise


app = FastAPI(title="Borgitory - BorgBackup Web Manager", lifespan=lifespan)
app.add_middleware(
    CrossSiteRequestMiddleware, trusted_origins=trusted_origins_from_env()
)

static_path = get_static_directory()
template_path = get_template_directory()

logger.info(f"Resolved paths - static: {static_path}, template: {template_path}")

if os.path.exists(static_path):
    app.mount("/static", StaticFiles(directory=static_path), name="static")
else:
    logger.warning(
        f"Static directory '{static_path}' not found - static files will not be served"
    )

templates = Jinja2Templates(directory=template_path)

app.include_router(
    auth.router,
    prefix="/auth",
    tags=["auth"],
)

app.include_router(
    repositories.router,
    prefix="/api/repositories",
    tags=["repositories"],
)

app.include_router(
    repository_stats.router,
    prefix="/api/repositories",
    tags=["repository-stats"],
)

app.include_router(
    jobs.router,
    prefix="/api/jobs",
    tags=["jobs"],
)

app.include_router(
    schedules.router,
    prefix="/api/schedules",
    tags=["schedules"],
)


app.include_router(
    cloud_sync.router,
    prefix="/api/cloud-sync",
    tags=["cloud-sync"],
)

app.include_router(
    prune.router,
    prefix="/api/prune",
    tags=["prune"],
)

app.include_router(
    backups.router,
    prefix="/api/backups",
    tags=["backups"],
)

app.include_router(
    repository_check_configs.router,
    prefix="/api/repository-check-configs",
    tags=["repository-check-configs"],
)

app.include_router(
    notifications.router,
    prefix="/api/notifications",
    tags=["notifications"],
)

app.include_router(
    shared.router,
    prefix="/api/shared",
    tags=["shared"],
)

app.include_router(
    tabs.router,
    prefix="/api/tabs",
    tags=["tabs"],
)

app.include_router(
    packages.router,
    prefix="/api/packages",
    tags=["packages"],
)

app.include_router(debug.router)


# Valid tab pages and their corresponding API endpoints
VALID_TABS = {
    "repositories": "/api/tabs/repositories",
    "backups": "/api/tabs/backups",
    "schedules": "/api/tabs/schedules",
    "cloud-sync": "/api/tabs/cloud-sync",
    "archives": "/api/tabs/archives",
    "statistics": "/api/tabs/statistics",
    "jobs": "/api/tabs/jobs",
    "notifications": "/api/tabs/notifications",
    "packages": "/api/tabs/packages",
    "prune": "/api/tabs/prune",
    "repository-check": "/api/tabs/repository-check",
    "debug": "/api/tabs/debug",
}


def _render_page_with_tab(
    request: Request, current_user: User, active_tab: str, initial_content_url: str
) -> _TemplateResponse:
    """Helper to render the main page with a specific tab active."""
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "current_user": current_user,
            "active_tab": active_tab,
            "initial_content_url": initial_content_url,
        },
    )


@app.get("/health", include_in_schema=False)
async def health() -> dict[str, str]:
    """Unauthenticated liveness probe. Reveals nothing about the instance."""
    return {"status": "ok"}


@app.get("/")
async def root(
    request: Request, db: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    current_user = await auth.get_current_user_optional(request, db)

    if not current_user:
        return RedirectResponse(url="/login?next=/repositories", status_code=302)

    # Redirect to repositories tab
    return RedirectResponse(url="/repositories", status_code=302)


@app.get("/login", response_model=None)
async def login_page(
    request: Request, db: AsyncSession = Depends(get_db)
) -> RedirectResponse | _TemplateResponse:
    current_user = await auth.get_current_user_optional(request, db)
    safe_next_url = safe_redirect_target(request.query_params.get("next"))

    if current_user:
        return RedirectResponse(url=safe_next_url, status_code=302)

    return templates.TemplateResponse(request, "login.html", {"next": safe_next_url})


# Dynamic route for all tab pages
@app.get("/{tab_name}", response_model=None)
async def tab_page(
    tab_name: str, request: Request, db: AsyncSession = Depends(get_db)
) -> RedirectResponse | _TemplateResponse:
    if tab_name not in VALID_TABS:
        raise HTTPException(status_code=404, detail="Page not found")

    current_user = await auth.get_current_user_optional(request, db)
    if not current_user:
        return RedirectResponse(url=f"/login?next=/{tab_name}", status_code=302)

    return _render_page_with_tab(request, current_user, tab_name, VALID_TABS[tab_name])
