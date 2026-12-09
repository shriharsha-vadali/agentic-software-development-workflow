"""
app/orchestrator/queue.py
-------------------------
Durable task queue abstraction with Redis Streams (production) and
InMemoryTaskQueue (deterministic unit testing / explicit local dev).
"""

from __future__ import annotations

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskMessage:
    """Serialized task delivery envelope transported over the queue."""

    task_id: str
    job_id: int
    stage: str
    attempt_number: int = 0
    enqueued_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    delivery_id: str = ""

    def to_fields(self) -> dict[str, str]:
        return {
            "task_id": self.task_id,
            "job_id": str(self.job_id),
            "stage": self.stage,
            "attempt_number": str(self.attempt_number),
            "enqueued_at": self.enqueued_at,
        }

    @classmethod
    def from_fields(cls, fields: dict[str, Any], delivery_id: str = "") -> TaskMessage:
        return cls(
            task_id=str(fields["task_id"]),
            job_id=int(fields["job_id"]),
            stage=str(fields["stage"]),
            attempt_number=int(fields.get("attempt_number", 0)),
            enqueued_at=str(fields.get("enqueued_at", "")),
            delivery_id=delivery_id,
        )


class TaskQueueError(Exception):
    """Raised when queue transport operations fail."""


class TaskQueueBackend(ABC):
    """Abstract transport for durable task delivery."""

    @abstractmethod
    async def publish(self, message: TaskMessage) -> str:
        """Publish a task message and return its transport delivery ID."""

    @abstractmethod
    async def consume(
        self, consumer_name: str, count: int = 1, block_ms: int = 1000
    ) -> list[TaskMessage]:
        """Consume up to `count` task messages for `consumer_name`."""

    @abstractmethod
    async def ack(self, delivery_id: str) -> None:
        """Acknowledge successful processing/handling of a delivered message."""

    async def reclaim_pending(
        self, consumer_name: str, min_idle_ms: int = 60_000, count: int = 10
    ) -> list[TaskMessage]:
        """Reclaim abandoned pending messages that have exceeded `min_idle_ms`."""
        return []

    @abstractmethod
    async def ping(self) -> bool:
        """Check queue backend connectivity."""

    @abstractmethod
    async def queue_depth(self) -> int:
        """Return approximate pending/queued stream length."""

    @abstractmethod
    async def close(self) -> None:
        """Close underlying transport connections."""


class InMemoryTaskQueue(TaskQueueBackend):
    """Deterministic in-memory queue backend for unit tests and explicit local dev."""

    def __init__(self) -> None:
        self._queue: deque[TaskMessage] = deque()
        self._unacked: dict[str, TaskMessage] = {}
        self._seq: int = 0
        self._closed: bool = False

    async def publish(self, message: TaskMessage) -> str:
        if self._closed:
            raise TaskQueueError("InMemoryTaskQueue is closed.")
        self._seq += 1
        delivery_id = f"mem-{self._seq}"
        stored = TaskMessage(
            task_id=message.task_id,
            job_id=message.job_id,
            stage=message.stage,
            attempt_number=message.attempt_number,
            enqueued_at=message.enqueued_at,
            delivery_id=delivery_id,
        )
        self._queue.append(stored)
        return delivery_id

    async def consume(
        self, consumer_name: str, count: int = 1, block_ms: int = 1000
    ) -> list[TaskMessage]:
        if self._closed:
            return []
        if not self._queue and block_ms > 0:
            await asyncio.sleep(min(block_ms / 1000.0, 0.05))
        items: list[TaskMessage] = []
        while self._queue and len(items) < count:
            msg = self._queue.popleft()
            self._unacked[msg.delivery_id] = msg
            items.append(msg)
        return items

    async def ack(self, delivery_id: str) -> None:
        self._unacked.pop(delivery_id, None)

    async def ping(self) -> bool:
        return not self._closed

    async def queue_depth(self) -> int:
        return len(self._queue)

    async def close(self) -> None:
        self._closed = True


class RedisTaskQueue(TaskQueueBackend):
    """Production async Redis Streams queue backend using Consumer Groups."""

    def __init__(
        self,
        redis_url: str,
        stream_name: str = "agentic:tasks",
        consumer_group: str = "agentic-workers",
        client: Any = None,
        max_stream_len: int = 10_000,
    ) -> None:
        self.redis_url = redis_url
        self.stream_name = stream_name
        self.consumer_group = consumer_group
        self._external_client = client is not None
        self._client = client
        self._group_initialized = False
        self.max_stream_len = max_stream_len

    async def _get_client(self) -> Any:
        if self._client is None:
            import redis.asyncio as aioredis

            self._client = aioredis.from_url(
                self.redis_url,
                encoding="utf-8",
                decode_responses=True,
            )
        return self._client

    async def ensure_group(self) -> None:
        if self._group_initialized:
            return
        client = await self._get_client()
        try:
            await client.xgroup_create(
                name=self.stream_name,
                groupname=self.consumer_group,
                id="0",
                mkstream=True,
            )
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise TaskQueueError(f"Failed to initialize Redis consumer group: {exc}") from exc
        self._group_initialized = True

    async def publish(self, message: TaskMessage) -> str:
        try:
            client = await self._get_client()
            await self.ensure_group()
            fields = {"payload": json.dumps(message.to_fields())}
            msg_id = await client.xadd(
                self.stream_name,
                fields,
                maxlen=self.max_stream_len,
                approximate=True,
            )
            return str(msg_id)
        except TaskQueueError:
            raise
        except Exception as exc:
            raise TaskQueueError(f"Redis publish failed: {exc}") from exc

    async def consume(
        self, consumer_name: str, count: int = 1, block_ms: int = 1000
    ) -> list[TaskMessage]:
        try:
            client = await self._get_client()
            await self.ensure_group()
            entries = await client.xreadgroup(
                groupname=self.consumer_group,
                consumername=consumer_name,
                streams={self.stream_name: ">"},
                count=count,
                block=block_ms,
            )
            results: list[TaskMessage] = []
            for _stream, messages in entries or []:
                for msg_id, raw_fields in messages:
                    payload_str = raw_fields.get("payload")
                    parsed = json.loads(payload_str) if payload_str else raw_fields
                    results.append(TaskMessage.from_fields(parsed, delivery_id=str(msg_id)))
            return results
        except Exception as exc:
            raise TaskQueueError(f"Redis consume failed: {exc}") from exc

    async def ack(self, delivery_id: str) -> None:
        try:
            client = await self._get_client()
            await client.xack(self.stream_name, self.consumer_group, delivery_id)
        except Exception as exc:
            raise TaskQueueError(f"Redis ack failed: {exc}") from exc

    async def reclaim_pending(
        self, consumer_name: str, min_idle_ms: int = 60_000, count: int = 10
    ) -> list[TaskMessage]:
        """Reclaim idle pending entries from crashed consumers using Redis XAUTOCLAIM."""
        try:
            client = await self._get_client()
            await self.ensure_group()
            resp = await client.xautoclaim(
                name=self.stream_name,
                groupname=self.consumer_group,
                consumername=consumer_name,
                min_idle_time=min_idle_ms,
                start_id="0-0",
                count=count,
            )
            entries = resp[1] if isinstance(resp, (tuple, list)) and len(resp) >= 2 else []
            results: list[TaskMessage] = []
            for msg_id, raw_fields in entries:
                if not raw_fields:
                    continue
                payload_str = raw_fields.get("payload")
                parsed = json.loads(payload_str) if payload_str else raw_fields
                results.append(TaskMessage.from_fields(parsed, delivery_id=str(msg_id)))
            return results
        except Exception as exc:
            raise TaskQueueError(f"Redis reclaim_pending failed: {exc}") from exc

    async def ping(self) -> bool:
        try:
            client = await self._get_client()
            return bool(await client.ping())
        except Exception:
            return False

    async def queue_depth(self) -> int:
        try:
            client = await self._get_client()
            return int(await client.xlen(self.stream_name))
        except Exception:
            return 0

    async def close(self) -> None:
        if not self._external_client and self._client is not None:
            await self._client.aclose()
            self._client = None


def create_task_queue(settings: Settings) -> TaskQueueBackend:
    """
    Create the configured TaskQueueBackend.
    Never silently falls back to InMemoryTaskQueue when 'redis' is configured.
    """
    backend = settings.task_queue_backend.strip().lower()
    if backend == "redis":
        return RedisTaskQueue(
            redis_url=settings.redis_url,
            stream_name=settings.redis_stream_name,
            consumer_group=settings.redis_consumer_group,
        )
    if backend == "memory":
        return InMemoryTaskQueue()
    raise TaskQueueError(f"Unsupported task_queue_backend: {backend!r}")
