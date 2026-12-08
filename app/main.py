"""
app/main.py
-----------
FastAPI application foundation, lifespan management, and API router assembly
for the Agentic Software Development Workflow.

Architecture decisions
----------------------
1. Lifespan context manager:
   Uses the modern async context manager pattern (@asynccontextmanager)
   recommended by FastAPI / Starlette, replacing legacy @app.on_event("startup")
   and @app.on_event("shutdown").
   - Startup:
     Ensures runtime workspace directory exists and initializes database tables
     via init_db().
   - Shutdown:
     Disposes of the database engine and connection pool via dispose_db().

2. Separation of concerns:
   main.py contains zero business logic and zero database queries.
   It acts strictly as an application assembly root and lifespan coordinator.

3. Configuration integration:
   Reuses get_settings() from app.core.config for application metadata and logging.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar

from fastapi import FastAPI, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.adapters.github import GitHubClient
from app.api.health import router as health_router
from app.api.jobs import router as jobs_router
from app.core.config import get_settings
from app.db.session import AsyncSessionLocal, dispose_db, init_db
from app.orchestrator.queue import TaskQueueBackend, create_task_queue
from app.orchestrator.workflow import JobOrchestrator

logger = logging.getLogger(__name__)
correlation_id_ctx: ContextVar[str] = ContextVar("correlation_id", default="")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Manage application startup and shutdown lifecycle events.

    Startup:
    - Verifies / creates configured workspace directory.
    - Initializes persistent database tables via init_db().
    - Initializes application-scoped GitHubClient and JobOrchestrator on app.state.
    - Runs startup recovery for interrupted jobs.

    Shutdown:
    - Cancels active orchestrator background tasks.
    - Closes application-scoped GitHubClient.
    - Disposes of database engine connections via dispose_db().
    Guaranteed by try/finally even if init_db() or application runtime raises an error.
    """
    settings = get_settings()
    logger.info("Application starting up...")

    # Ensure workspace directory exists
    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    logger.debug("Workspace directory verified at %s", settings.workspace_dir)

    github_client: GitHubClient | None = None
    orchestrator: JobOrchestrator | None = None
    task_queue: TaskQueueBackend | None = None

    try:
        # Initialize database tables
        logger.info("Initializing database tables...")
        await init_db()

        if isinstance(getattr(settings, "task_queue_backend", None), str):
            task_queue = create_task_queue(settings)

        github_client = GitHubClient(
            token=settings.github_token,
            base_url=settings.github_api_base_url,
            timeout=settings.github_timeout_seconds,
        )
        if isinstance(github_client.base_url, str):
            await github_client.start()

        orchestrator = JobOrchestrator(
            session_factory=AsyncSessionLocal,
            github_client=github_client,
            task_queue=task_queue,
        )
        app.state.task_queue = task_queue
        app.state.github_client = github_client
        app.state.orchestrator = orchestrator

        # Recover interrupted jobs on startup (fail-safe if tables not yet created)
        try:
            if task_queue is not None:
                recovered = await orchestrator.recover_interrupted_jobs_durable()
            else:
                recovered = await orchestrator.recover_interrupted_jobs()
            if recovered:
                logger.info("Startup recovery processed %d interrupted jobs.", recovered)
        except Exception as exc:
            logger.debug("Startup job recovery skipped: %s", exc)

        yield
    finally:
        # Shutdown: cancel active background tasks, close queue & GitHub client, dispose DB
        logger.info("Application shutting down...")
        if orchestrator is not None:
            await orchestrator.shutdown()
        if task_queue is not None:
            await task_queue.close()
        if github_client is not None:
            await github_client.close()
        app.state.task_queue = None
        app.state.orchestrator = None
        app.state.github_client = None
        await dispose_db()
        logger.info("Database connections disposed.")


def create_app() -> FastAPI:
    """Factory function to build and configure the FastAPI application."""
    application = FastAPI(
        title="Agentic Software Development Workflow",
        description=(
            "An AI-powered developer assistant that manages autonomous workflows to "
            "resolve GitHub issues and produce Pull Requests."
        ),
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def correlation_and_size_limit_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        corr_id = (request.headers.get("X-Correlation-ID") or "").strip() or uuid.uuid4().hex
        request.state.correlation_id = corr_id
        token = correlation_id_ctx.set(corr_id)
        try:
            max_bytes = get_settings().max_request_body_bytes
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    if int(content_length) > max_bytes:
                        return JSONResponse(
                            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                            content={
                                "detail": f"Request body exceeds maximum size ({max_bytes} bytes).",
                                "error_code": "PAYLOAD_TOO_LARGE",
                                "correlation_id": corr_id,
                            },
                            headers={"X-Correlation-ID": corr_id},
                        )
                except ValueError:
                    pass
            response = await call_next(request)
            response.headers["X-Correlation-ID"] = corr_id
            return response
        finally:
            correlation_id_ctx.reset(token)

    @application.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        corr_id = getattr(request.state, "correlation_id", None) or correlation_id_ctx.get() or ""
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": exc.detail,
                "error_code": f"HTTP_{exc.status_code}",
                "correlation_id": corr_id,
            },
            headers=getattr(exc, "headers", None) or {},
        )

    @application.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        corr_id = getattr(request.state, "correlation_id", None) or correlation_id_ctx.get() or ""
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "detail": jsonable_encoder(exc.errors()),
                "error_code": "VALIDATION_ERROR",
                "correlation_id": corr_id,
            },
        )

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        corr_id = getattr(request.state, "correlation_id", None) or correlation_id_ctx.get() or ""
        logger.error("Unhandled server error [%s]: %s", corr_id, type(exc).__name__, exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "detail": "Internal server error.",
                "error_code": "INTERNAL_SERVER_ERROR",
                "correlation_id": corr_id,
            },
        )

    # Register API routers (versioned /api/v1 + backward-compatible root)
    application.include_router(health_router)
    application.include_router(jobs_router, prefix="/api/v1")
    application.include_router(jobs_router)

    return application


app: FastAPI = create_app()
