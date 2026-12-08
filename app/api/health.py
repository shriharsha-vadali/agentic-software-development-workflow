"""
app/api/health.py
-----------------
Health, liveness, and readiness probe endpoints.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_db

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    """Predictable response payload for health/liveness check endpoints."""

    status: str = Field(
        default="healthy",
        description="Application operational status indicator.",
        examples=["healthy"],
    )


class ReadinessResponse(BaseModel):
    """Readiness probe payload indicating dependency health."""

    status: str = Field(..., examples=["ready"])
    database: str = Field(..., examples=["ok"])
    queue: str = Field(default="ok", examples=["ok"])


@router.get(
    "/health",
    response_model=HealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Health check probe",
    description="Returns simple operational status without exposing internal system details.",
)
async def health_check() -> HealthResponse:
    """Return application operational status."""
    return HealthResponse(status="healthy")


@router.get(
    "/health/live",
    response_model=HealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Liveness probe",
    description="Reports whether the application process is alive without external dependencies.",
)
async def liveness_check() -> HealthResponse:
    """Return liveness status."""
    return HealthResponse(status="alive")


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    status_code=status.HTTP_200_OK,
    summary="Readiness probe",
    description="Verifies required database and queue connectivity.",
    responses={
        status.HTTP_200_OK: {"model": ReadinessResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse},
    },
)
async def readiness_check(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> ReadinessResponse | JSONResponse:
    """Verify database and queue connectivity without exposing connection strings or secrets."""
    try:
        await db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("Readiness probe failed (DB): %s", type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "database": "unavailable", "queue": "unknown"},
        )

    settings = get_settings()
    task_queue = getattr(request.app.state, "task_queue", None)
    if settings.task_queue_backend == "redis":
        if task_queue is None or not await task_queue.ping():
            logger.warning("Readiness probe failed (Redis queue unavailable)")
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "not_ready", "database": "ok", "queue": "unavailable"},
            )

    return ReadinessResponse(status="ready", database="ok", queue="ok")
