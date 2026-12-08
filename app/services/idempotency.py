"""
app/services/idempotency.py
---------------------------
Persistent Idempotency-Key support for mutating API endpoints.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import IdempotencyRecord

logger = logging.getLogger(__name__)


class IdempotencyError(Exception):
    """Base exception for idempotency violations."""


class IdempotencyConflictError(IdempotencyError):
    """Raised when an Idempotency-Key is reused with a different request payload."""


class IdempotencyInProgressError(IdempotencyError):
    """Raised when a concurrent request with the same Idempotency-Key is still running."""


class IdempotencyService:
    """Manages persistent Idempotency-Key lifecycle, payload fingerprinting, and cleanup."""

    @staticmethod
    def compute_caller_scope(api_key: str | None) -> str:
        """Derive a non-reversible caller scope identifier without storing credentials."""
        if not api_key or not api_key.strip():
            return "anonymous"
        digest = hashlib.sha256(api_key.strip().encode("utf-8")).hexdigest()
        return f"key:{digest[:32]}"

    @staticmethod
    def compute_request_hash(payload: BaseModel | dict[str, Any] | None) -> str:
        """Compute canonical SHA-256 fingerprint of the request payload."""
        if payload is None:
            data: Any = {}
        elif isinstance(payload, BaseModel):
            data = payload.model_dump(mode="json")
        else:
            data = payload
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    async def cleanup_expired(db: AsyncSession) -> int:
        """Delete expired idempotency records."""
        now = datetime.now(UTC).replace(tzinfo=None)
        stmt = delete(IdempotencyRecord).where(IdempotencyRecord.expires_at < now)
        res = await db.execute(stmt)
        await db.commit()
        return int(getattr(res, "rowcount", 0) or 0)

    @classmethod
    async def begin_or_replay(
        cls,
        db: AsyncSession,
        *,
        key: str,
        caller_scope: str,
        operation: str,
        request_hash: str,
        ttl_seconds: int = 86400,
    ) -> tuple[IdempotencyRecord | None, JSONResponse | None]:
        """
        Start a new idempotent operation or replay a cached completed response.
        Raises IdempotencyConflictError on payload mismatch or IdempotencyInProgressError
        if another request with the same key is currently executing.
        """
        clean_key = key.strip()
        if not clean_key or len(clean_key) > 255:
            raise IdempotencyConflictError("Idempotency-Key must be between 1 and 255 characters.")

        now = datetime.now(UTC).replace(tzinfo=None)
        stmt = select(IdempotencyRecord).where(
            IdempotencyRecord.caller_scope == caller_scope,
            IdempotencyRecord.operation == operation,
            IdempotencyRecord.idempotency_key == clean_key,
        )
        existing = (await db.execute(stmt)).scalars().first()

        if existing is not None:
            if existing.expires_at < now:
                await db.delete(existing)
                await db.flush()
            else:
                if existing.request_hash != request_hash:
                    raise IdempotencyConflictError(
                        "Idempotency-Key cannot be reused with a different request payload."
                    )
                if existing.status == "in_progress":
                    raise IdempotencyInProgressError(
                        "A request with this Idempotency-Key is currently in progress."
                    )
                cached_body = json.loads(existing.response_body) if existing.response_body else {}
                return None, JSONResponse(
                    status_code=existing.response_status_code or 200,
                    content=cached_body,
                )

        record = IdempotencyRecord(
            idempotency_key=clean_key,
            caller_scope=caller_scope,
            operation=operation,
            request_hash=request_hash,
            status="in_progress",
            expires_at=now + timedelta(seconds=ttl_seconds),
        )
        db.add(record)
        try:
            await db.flush()
        except IntegrityError as exc:
            await db.rollback()
            raise IdempotencyInProgressError(
                "Concurrent request detected for the same Idempotency-Key."
            ) from exc

        return record, None

    @staticmethod
    async def complete(
        db: AsyncSession,
        record: IdempotencyRecord | None,
        status_code: int,
        response_data: Any,
    ) -> None:
        """Persist completed response for future idempotent replay."""
        if record is None:
            return
        if isinstance(response_data, BaseModel):
            serialized = response_data.model_dump_json()
        else:
            serialized = json.dumps(response_data, default=str)
        record.status = "completed"
        record.response_status_code = status_code
        record.response_body = serialized
        await db.commit()

    @staticmethod
    async def abort(db: AsyncSession, record: IdempotencyRecord | None) -> None:
        """Remove an in-progress idempotency record when an operation fails before completion."""
        if record is None:
            return
        try:
            await db.delete(record)
            await db.commit()
        except Exception:
            await db.rollback()
