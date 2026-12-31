"""FastAPI application factory.

Run with:  uvicorn app.main:create_app --factory
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import __version__
from app.api.routes import (
    approvals,
    auth,
    executions,
    health,
    observability,
    servers,
    tools,
    users,
)
from app.container import Overrides, build_container
from app.core.config import Settings, get_settings
from app.core.errors import AppError, RateLimited
from app.core.logging import configure_logging, get_logger
from app.core.telemetry import Telemetry
from app.middleware.request_context import REQUEST_ID_HEADER, RequestContextMiddleware

logger = get_logger(__name__)


def _error_body(request: Request, code: str, message: str, details: object = None) -> dict:  # type: ignore[type-arg]
    error: dict[str, object] = {
        "code": code,
        "message": message,
        "request_id": getattr(request.state, "request_id", None),
    }
    if details is not None:
        error["details"] = details
    return {"error": error}


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError) -> JSONResponse:
        headers = {"Retry-After": str(exc.retry_after)} if isinstance(exc, RateLimited) else None
        if exc.status_code == 401:
            headers = {"WWW-Authenticate": "Bearer"}
        return JSONResponse(
            _error_body(request, exc.code, exc.message, exc.details),
            status_code=exc.status_code,
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default response echoes the rejected input back. That input
        # can be a password or a secret, so only location and message are kept.
        errors = [
            {"location": ".".join(str(p) for p in e["loc"]), "message": e["msg"]}
            for e in exc.errors()
        ]
        return JSONResponse(
            _error_body(request, "validation_failed", "Request validation failed", errors),
            status_code=422,
        )

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.error("unhandled_exception", exc_info=exc)
        # Internals stay in the log; the client gets the request ID to quote.
        return JSONResponse(
            _error_body(request, "internal_error", "Internal server error"), status_code=500
        )


def create_app(settings: Settings | None = None, overrides: Overrides | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    overrides = overrides or Overrides()
    telemetry = Telemetry(settings, metric_reader=overrides.metric_reader)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logger.info("gateway_starting", environment=settings.environment, version=__version__)
        try:
            async with build_container(settings, telemetry, overrides) as container:
                app.state.container = container
                logger.info("gateway_started")
                yield
        finally:
            telemetry.shutdown()
            logger.info("gateway_stopped")

    # Interactive API docs expose the full API surface; keep them off in production.
    docs_enabled = not settings.is_production
    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description="Centralized gateway for MCP servers: discovery, authorization, "
        "approval, execution and audit.",
        debug=settings.debug,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url=f"{settings.api_prefix}/openapi.json" if docs_enabled else None,
        max_body_size=settings.max_request_body_bytes,
        telemetry={
            "tracer_provider": telemetry.tracer_provider,
            "meter_provider": telemetry.meter_provider,
            # FastAPI's telemetry logs include exception messages and stack
            # traces; ours go through the redacting structlog pipeline instead.
            "logs": False,
            "auto_configure": False,
        },
    )
    app.state.settings = settings
    app.state.telemetry = telemetry
    app.dependency_overrides[get_settings] = lambda: settings
    _register_error_handlers(app)

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", REQUEST_ID_HEADER],
            expose_headers=[REQUEST_ID_HEADER, "Retry-After"],
        )
    # Added last so it is outermost: every response, including CORS rejections,
    # gets a request ID and an access-log line.
    app.add_middleware(RequestContextMiddleware)

    app.include_router(health.router)
    api = APIRouter(prefix=settings.api_prefix)
    for module in (auth, users, servers, tools, executions, approvals, observability):
        api.include_router(module.router)
    app.include_router(api)
    return app
