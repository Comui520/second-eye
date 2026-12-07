import logging
import os
import sys
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from goodprice.config import Settings, get_settings
from goodprice.db import init_db, migrate_schema
from goodprice.media.budget import BudgetExceeded
from goodprice.scheduler import _sync_tasks, build_scheduler
from goodprice.services.crawl_service import CrawlService, TaskRunGuard
from goodprice.services.media_tools_service import MediaToolsService
from goodprice.services.seller_service import SellerService
from goodprice.services.settings_service import SettingsService
from goodprice.services.task_service import TaskService
from goodprice.web.media_routes import router as media_router
from goodprice.web.offer_routes import router as offer_router
from goodprice.web.resource_routes import router as resource_router
from goodprice.web.routes import router, templates
from goodprice.web.settings_sections import router as settings_sections_router

LOG_DIR = Path(__file__).resolve().parent.parent / "data" / "logs"


def _setup_logging(settings: Optional[Settings] = None) -> None:
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # HTTPX includes the full request URL, which can contain signed query parameters.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if root.handlers:
        root.handlers.clear()
    if sys.stderr is not None:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        root.addHandler(console)
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        log_dir = (settings.data_root / "logs") if settings else LOG_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_dir / "app.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)


logger = logging.getLogger(__name__)


def _make_crawl_service(session_factory, settings_service, guard):
    runtime = settings_service.get()
    from goodprice.analysis.llm import LLMClient
    from goodprice.crawler.xianyu import XianyuAdapter
    from goodprice.media.budget import MediaBudget
    from goodprice.media.processing import MediaProcessor
    from goodprice.notify.log import LogNotifier
    from goodprice.notify.registry import build_enabled_notifiers
    from goodprice.services.media_service import MediaService

    adapter = XianyuAdapter(cookie=runtime.xianyu_cookie, proxy=runtime.proxy,
        search_backend=runtime.xianyu_search_backend, search_pages=runtime.xianyu_search_pages,
        request_interval_seconds=runtime.execution_platform_interval_seconds,
        cookie_update=settings_service.replace_cookie)
    seller_service = SellerService(session_factory, adapter=adapter)
    llm = LLMClient(
        base_url=runtime.llm_base_url,
        api_key=runtime.llm_api_key,
        model=runtime.llm_model,
        api_format=runtime.llm_api_format,
    )
    vision = (
        LLMClient(
            base_url=runtime.vision_base_url,
            api_key=runtime.vision_api_key,
            model=runtime.vision_model,
            api_format=runtime.vision_api_format,
            allow_image_fallback=False,
        )
        if runtime.vision_enabled
        else LLMClient(base_url="", api_key="", model="")
    )
    notifiers = [("log", LogNotifier()), *build_enabled_notifiers(runtime)]
    return CrawlService(
        session_factory=session_factory,
        adapter=adapter,
        llm=llm,
        vision=vision,
        notifiers=notifiers,
        settings_service=settings_service,
        guard=guard,
        seller_service=seller_service,
        media_service=MediaService(session_factory, MediaProcessor(MediaBudget(
            runtime.data_root / "media-cache", runtime.media_cache_mib * 1024**2,
            runtime.media_retention_days * 86400))),
    )


def _make_login_session(settings_service, settings: Settings, *, verification_store=None, wake=None):
    from goodprice.crawler.login import LoginSession

    return LoginSession(
        settings_service,
        profile_dir=settings.data_root / "browser_profile",
        runtime_mode=settings.runtime_mode,
        novnc_enabled=settings.enable_novnc,
        verification_store=verification_store,
        wake=wake,
    )


def _browser_page(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "") and not request.url.path.startswith(("/api/", "/media/", "/static/"))


def _page_problem(request: Request, status: int, message: str):
    area = request.url.path.split("/", 2)[1]
    back_label = {"tasks": "返回监控任务", "listings": "返回命中列表", "settings": "返回设置",
                  "notifications": "返回消息通知"}.get(area)
    return templates.TemplateResponse(request, "page_error.html", {
        "active": area if back_label else "", "error_title": "页面不存在" if status == 404 else "操作未完成",
        "error_message": message, "back_url": f"/{area}" if back_label else "/",
        "back_label": back_label or "返回监控概览",
    }, status_code=status)


async def _handle_http_problem(request: Request, exc: StarletteHTTPException):
    if not _browser_page(request) or not 400 <= exc.status_code < 500:
        return await http_exception_handler(request, exc)
    message = "链接可能已失效，可从导航重新打开页面。" if exc.status_code == 404 else "请检查输入，然后重新操作。"
    if isinstance(exc.detail, str) and exc.detail != "Not Found":
        message = exc.detail
    return _page_problem(request, exc.status_code, message)


async def _handle_invalid_page_request(request: Request, exc: RequestValidationError):
    if not _browser_page(request):
        return await request_validation_exception_handler(request, exc)
    return _page_problem(request, 422, "有些输入不符合要求，请返回页面检查后重试。")


def build_app(
    settings: Optional[Settings] = None,
    session_factory=None,
    with_scheduler: bool = True,
    execution_factory=None,
) -> FastAPI:
    settings = settings or get_settings()
    _setup_logging(settings)
    if session_factory is None:
        init_db(settings.database_url)
        from goodprice.db import make_session_factory

        session_factory = make_session_factory(settings.database_url)
    else:
        from goodprice.db import Base

        Base.metadata.create_all(session_factory().get_bind())
    migrate_schema(session_factory)

    settings_service = SettingsService(session_factory, base=settings)
    media_tools = MediaToolsService(settings_service)
    task_service = TaskService(session_factory,
        default_interval_minutes=lambda: settings_service.get().default_crawl_interval_minutes)
    guard = TaskRunGuard()

    from goodprice.execution.pipeline import build_pipeline
    task_queue = (execution_factory or build_pipeline)(session_factory, settings_service)
    verification_store = getattr(task_queue, "store", None)
    login_session = _make_login_session(settings_service, settings, verification_store=verification_store,
                                        wake=getattr(task_queue, "wake", None))
    guard.provider = task_queue.running_ids
    scheduler = (
        build_scheduler(session_factory, task_queue.submit, task_service,
                        jitter_seconds=lambda: settings_service.get().default_crawl_jitter_minutes * 60)
        if with_scheduler
        else None
    )

    def sync_scheduler() -> None:
        if scheduler is not None:
            _sync_tasks(session_factory, task_queue.submit, task_service, scheduler,
                        jitter_seconds=lambda: settings_service.get().default_crawl_jitter_minutes * 60)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        media_tools.start()
        task_queue.start()
        try:
            if scheduler is not None:
                app.state.scheduler = scheduler
                app.state.scheduler.start()
            yield
        finally:
            media_tools.stop()
            login_session.stop()
            try:
                if scheduler is not None and scheduler.running:
                    scheduler.shutdown(wait=False)
            finally:
                task_queue.stop()

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.add_exception_handler(StarletteHTTPException, _handle_http_problem)
    app.add_exception_handler(RequestValidationError, _handle_invalid_page_request)
    @app.exception_handler(BudgetExceeded)
    async def media_busy_handler(request, exc):
        return JSONResponse({"detail": "媒体处理繁忙或磁盘预算不足，请稍后重试"},
                            status_code=503, headers={"Retry-After": "5"})
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "web" / "static")), name="static")
    app.state.session_factory = session_factory
    app.state.settings_service = settings_service
    app.state.media_tools = media_tools
    app.state.task_service = task_service
    app.state.run_job = task_queue.submit
    app.state.run_reanalyze = task_queue.submit_reanalysis
    app.state.coordinator = task_queue
    app.state.resource_guard = getattr(getattr(task_queue, "pipeline", None), "guard", None)
    app.state.guard = guard
    app.state.sync_scheduler = sync_scheduler
    app.state.task_queue = task_queue
    app.state.xianyu_verification_store = verification_store
    app.state.login_session = login_session
    app.include_router(router)
    app.include_router(offer_router)
    app.include_router(media_router)
    app.include_router(settings_sections_router)
    app.include_router(resource_router)
    return app


def create_app() -> FastAPI:
    """ASGI factory: importing the module never opens a database or starts work."""
    return build_app()


def main() -> None:
    uvicorn.run("goodprice.main:create_app", factory=True, host="0.0.0.0", port=8000, reload=False)
