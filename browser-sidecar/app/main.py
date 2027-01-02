"""FastAPI application for the internal browser-sidecar service."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.browser import (
    BrowserEngine,
    BrowserManager,
    BrowserUnavailableError,
    PlaywrightChromeEngine,
    QueueFullError,
)
from app.config import Settings
from app.schemas import BrowseRequest, BrowseResponse, HealthResponse
from app.security import SecurityError, validate_url
from app.ssrf_proxy import SSRFProxy

logger = logging.getLogger("browser_sidecar.main")


def build_engine(settings: Settings) -> BrowserEngine:
    """Select the configured browser engine; Camoucat is imported lazily."""
    if settings.browser_engine == "chrome":
        return PlaywrightChromeEngine(settings=settings)
    if settings.browser_engine == "camoucat":
        from app.camoucat_engine import CamoucatEngine

        return CamoucatEngine(settings=settings)
    raise ValueError(f"Unsupported browser_engine: {settings.browser_engine!r}")


def create_app(
    *,
    settings: Settings | None = None,
    manager: Any | None = None,
    start_proxy: bool = True,
    warm_start: bool = False,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    proxy = SSRFProxy(allowed_ports=cfg.allowed_ports) if start_proxy else None

    if manager is None:
        engine = build_engine(cfg)
        browser_manager: Any = BrowserManager(
            settings=cfg,
            engine=engine,
            proxy_url_provider=lambda: proxy.url if proxy is not None else "",
        )
    else:
        browser_manager = manager

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if proxy is not None:
            await proxy.start()
        if warm_start:
            await browser_manager.startup()
        if hasattr(browser_manager, "start_background_tasks"):
            browser_manager.start_background_tasks()
        try:
            yield
        finally:
            await browser_manager.shutdown()
            if proxy is not None:
                await proxy.stop()

    app = FastAPI(
        title="Firecrawl Browser Sidecar",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error in browser-sidecar: %s", type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error_code": "internal_error",
                "error_message": "Internal browser sidecar error",
            },
        )

    @app.get("/healthz", response_model=HealthResponse)
    async def healthz() -> HealthResponse:
        proxy_running = proxy.running if proxy is not None else True
        return browser_manager.health(proxy_running=proxy_running)

    @app.post("/v1/browse", response_model=BrowseResponse)
    async def browse(req: BrowseRequest) -> Any:
        try:
            validate_url(req.url, cfg.allowed_ports)
        except SecurityError as exc:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error_code": exc.code,
                    "error_message": exc.message,
                },
            )

        try:
            return await browser_manager.browse(req)
        except QueueFullError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "error_code": "queue_full",
                    "error_message": str(exc),
                },
            )
        except BrowserUnavailableError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "error_code": "browser_unavailable",
                    "error_message": str(exc),
                },
            )

    return app


app = create_app(start_proxy=True, warm_start=False)
