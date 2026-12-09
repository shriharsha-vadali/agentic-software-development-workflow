"""
app/orchestrator/worker.py
--------------------------
Independent durable worker process consuming tasks from TaskQueueBackend,
acquiring SQL-backed leases with fencing tokens, validating server-side
authorization gates, executing workflow stages, and handling retries/DLQ.

Run standalone:
    python -m app.orchestrator.worker
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.github import GitHubClient
from app.core.config import Settings, get_settings
from app.db.models import JobStatus, WorkerHeartbeat
from app.db.session import AsyncSessionLocal, dispose_db, init_db
from app.orchestrator.dispatch import CancellationManager, TaskDispatcher, TaskRepository
from app.orchestrator.leases import FencingError, LeaseManager
from app.orchestrator.queue import TaskMessage, TaskQueueBackend, create_task_queue
from app.orchestrator.retry import RetryPolicy, classify_failure
from app.orchestrator.state_machine import JobStateMachine
from app.orchestrator.workflow import JobOrchestrator
from app.services.workflow_auth import WorkflowAuthorizationPolicy

logger = logging.getLogger(__name__)


class WorkerExecutor:
    """Durable background worker executing workflow stages with lease fencing."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        task_queue: TaskQueueBackend,
        orchestrator: JobOrchestrator,
        worker_id: str | None = None,
        concurrency: int = 4,
        lease_seconds: float = 60.0,
        heartbeat_interval_seconds: float = 15.0,
        outbox_poll_interval_seconds: float = 2.0,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.task_queue = task_queue
        self.orchestrator = orchestrator
        self.worker_id = (
            worker_id or f"worker-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        )
        self.concurrency = concurrency
        self.lease_seconds = lease_seconds
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self.outbox_poll_interval_seconds = outbox_poll_interval_seconds
        self.retry_policy = retry_policy or RetryPolicy()

        self._stop_event = asyncio.Event()
        self._semaphore = asyncio.Semaphore(concurrency)
        self._in_flight: set[asyncio.Task[None]] = set()

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(UTC).replace(tzinfo=None)

    async def record_heartbeat(self, status: str = "active") -> None:
        """Upsert WorkerHeartbeat record for operational health monitoring."""
        now = self._utcnow()
        async with self.session_factory() as db:
            hb = (
                (
                    await db.execute(
                        select(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == self.worker_id)
                    )
                )
                .scalars()
                .first()
            )
            if hb is None:
                hb = WorkerHeartbeat(
                    worker_id=self.worker_id,
                    hostname=socket.gethostname(),
                    pid=os.getpid(),
                    status=status,
                    active_tasks=len(self._in_flight),
                    last_heartbeat_at=now,
                )
                db.add(hb)
            else:
                hb.status = status
                hb.active_tasks = len(self._in_flight)
                hb.last_heartbeat_at = now
            await db.commit()

    async def run_maintenance_cycle(self) -> None:
        """Reclaim expired leases, re-queue stale tasks, and publish pending outbox."""
        async with self.session_factory() as db:
            expired_leases = await LeaseManager.reclaim_expired_leases(db)
            for lease in expired_leases:
                task = await TaskRepository.get_task(db, lease.task_id)
                if task is None or task.task_status in ("completed", "cancelled", "dead_letter"):
                    continue
                if await CancellationManager.is_cancelled(db, task.job_id):
                    task.task_status = "cancelled"
                    continue
                if (task.attempt_number or 0) + 1 >= (
                    task.max_attempts or self.retry_policy.max_attempts
                ):
                    await TaskRepository.record_dead_letter(
                        db,
                        task=task,
                        classification="retryable",
                        error_message="Lease expired and maximum recovery attempts exhausted.",
                    )
                else:
                    task.attempt_number = (task.attempt_number or 0) + 1
                    task.task_status = "queued"
                    task.outbox_status = "pending"
                    task.last_error = "Recovered after worker lease expiration."
            await db.commit()
            await TaskDispatcher.publish_pending_outbox(db, self.task_queue)

        reclaimed_msgs = await self.task_queue.reclaim_pending(
            consumer_name=self.worker_id,
            min_idle_ms=max(1000, int(self.lease_seconds * 1000)),
            count=self.concurrency,
        )
        for rmsg in reclaimed_msgs:
            await self.process_message(rmsg)

    async def process_message(self, msg: TaskMessage) -> None:
        """
        Process a single TaskMessage with strict authorization verification,
        SQL lease acquisition, fencing checks, and failure classification.
        """
        async with self.session_factory() as db:
            task = await TaskRepository.get_task(db, msg.task_id)
            if task is None:
                logger.warning("Ignoring unknown task_id=%s", msg.task_id)
                if msg.delivery_id:
                    await self.task_queue.ack(msg.delivery_id)
                return

            if task.task_status != "queued":
                logger.debug(
                    "Skipping duplicate/non-queued task %s (status=%s)",
                    task.id,
                    task.task_status,
                )
                if msg.delivery_id:
                    await self.task_queue.ack(msg.delivery_id)
                return

            if await CancellationManager.is_cancelled(db, task.job_id):
                task.task_status = "cancelled"
                await db.commit()
                if msg.delivery_id:
                    await self.task_queue.ack(msg.delivery_id)
                return

            job = await self.orchestrator._get_job(db, task.job_id)

            # Server-side authorization gate: queue messages are NEVER authorization tokens
            try:
                if task.stage == "planning":
                    WorkflowAuthorizationPolicy.authorize_start_planning(job)
                elif task.stage == "execution":
                    WorkflowAuthorizationPolicy.authorize_execution(job)
                elif task.stage == "pull_request":
                    WorkflowAuthorizationPolicy.authorize_pr_creation(job)
                else:
                    raise ValueError(f"Unsupported task stage: {task.stage!r}")
            except Exception as auth_exc:
                logger.warning(
                    "Worker rejected unauthorized task %s (job=%d, stage=%s): %s",
                    task.id,
                    task.job_id,
                    task.stage,
                    auth_exc,
                )
                await TaskRepository.record_dead_letter(
                    db,
                    task=task,
                    classification="non_retryable",
                    error_message=str(auth_exc),
                )
                if msg.delivery_id:
                    await self.task_queue.ack(msg.delivery_id)
                return

            # Acquire SQL lease & monotonic fencing token
            attempt = (task.attempt_number or 0) + 1
            lease = await LeaseManager.acquire_lease(
                db,
                task_id=task.id,
                job_id=task.job_id,
                worker_id=self.worker_id,
                stage=task.stage,
                attempt_number=attempt,
                lease_seconds=self.lease_seconds,
            )
            if lease is None:
                logger.info(
                    "Could not acquire lease for task %s (job=%d); skipping.",
                    task.id,
                    task.job_id,
                )
                if msg.delivery_id:
                    await self.task_queue.ack(msg.delivery_id)
                return

            task.task_status = "running"
            task.attempt_number = attempt
            await db.commit()

            lease_id = lease.id
            fencing_token = lease.fencing_token

        # Run stage with periodic lease renewal & cancellation monitoring
        renew_stop = asyncio.Event()

        async def _renew_loop() -> None:
            while not renew_stop.is_set():
                await asyncio.sleep(min(self.heartbeat_interval_seconds, self.lease_seconds / 2.0))
                if renew_stop.is_set():
                    break
                async with self.session_factory() as rdb:
                    ok = await LeaseManager.renew_lease(
                        rdb,
                        lease_id=lease_id,
                        worker_id=self.worker_id,
                        fencing_token=fencing_token,
                        lease_seconds=self.lease_seconds,
                    )
                    if not ok:
                        break

        renew_task = asyncio.create_task(_renew_loop())
        try:
            if msg.stage == "planning":
                await self.orchestrator.run_planning_phase(msg.job_id, fail_job_on_error=False)
            elif msg.stage == "execution":
                await self.orchestrator.run_execution_phase(msg.job_id, fail_job_on_error=False)
            elif msg.stage == "pull_request":
                await self.orchestrator.complete_pull_request(msg.job_id, fail_job_on_error=False)

            async with self.session_factory() as vdb:
                await LeaseManager.verify_lease(
                    vdb,
                    lease_id=lease_id,
                    worker_id=self.worker_id,
                    fencing_token=fencing_token,
                )
                done_task = await TaskRepository.get_task(vdb, msg.task_id)
                if done_task is not None:
                    done_task.task_status = "completed"
                    done_task.last_error = None
                    await vdb.commit()
                await LeaseManager.release_lease(
                    vdb, lease_id=lease_id, fencing_token=fencing_token, status="released"
                )

            if msg.delivery_id:
                await self.task_queue.ack(msg.delivery_id)

        except FencingError as fence_exc:
            logger.warning("Worker fenced on task %s: %s", msg.task_id, fence_exc)
            if msg.delivery_id:
                await self.task_queue.ack(msg.delivery_id)
        except Exception as exc:
            classification = classify_failure(exc)
            async with self.session_factory() as edb:
                err_task = await TaskRepository.get_task(edb, msg.task_id)
                if err_task is not None:
                    if (
                        classification == "retryable"
                        and err_task.attempt_number < err_task.max_attempts
                    ):
                        retry_after = getattr(exc, "retry_after", None)
                        delay = self.retry_policy.compute_delay_seconds(
                            err_task.attempt_number, retry_after=retry_after
                        )
                        err_task.task_status = "queued"
                        err_task.outbox_status = "pending"
                        err_task.error_classification = "retryable"
                        err_task.last_error = str(exc)
                        err_task.next_retry_at = self._utcnow() + timedelta(seconds=delay)
                        await edb.commit()
                    else:
                        await TaskRepository.record_dead_letter(
                            edb,
                            task=err_task,
                            classification=classification,
                            error_message=str(exc),
                        )
                        err_job = await self.orchestrator._get_job(edb, err_task.job_id)
                        if err_job.status not in (JobStatus.COMPLETED, JobStatus.FAILED):
                            JobStateMachine.transition(
                                err_job, JobStatus.FAILED, error_message=str(exc)
                            )
                            await edb.commit()
                await LeaseManager.release_lease(
                    edb, lease_id=lease_id, fencing_token=fencing_token, status="released"
                )
            if msg.delivery_id:
                await self.task_queue.ack(msg.delivery_id)
        finally:
            renew_stop.set()
            renew_task.cancel()
            try:
                await renew_task
            except (asyncio.CancelledError, Exception):
                pass

    async def run_once(self) -> int:
        """Run one maintenance + consume cycle (useful for deterministic testing)."""
        await self.record_heartbeat("active")
        await self.run_maintenance_cycle()
        messages = await self.task_queue.consume(
            consumer_name=self.worker_id, count=self.concurrency, block_ms=50
        )
        for m in messages:
            await self.process_message(m)
        return len(messages)

    async def run_forever(self) -> None:
        """Main worker loop until stop() is called."""
        logger.info("Worker %s starting (concurrency=%d)", self.worker_id, self.concurrency)
        await self.record_heartbeat("active")
        last_maint = 0.0
        try:
            while not self._stop_event.is_set():
                now_mono = asyncio.get_running_loop().time()
                if now_mono - last_maint >= self.outbox_poll_interval_seconds:
                    await self.record_heartbeat("active")
                    await self.run_maintenance_cycle()
                    last_maint = now_mono

                messages = await self.task_queue.consume(
                    consumer_name=self.worker_id,
                    count=max(1, self.concurrency - len(self._in_flight)),
                    block_ms=500,
                )
                for msg in messages:
                    await self._semaphore.acquire()

                    async def _run_and_release(m: TaskMessage = msg) -> None:
                        try:
                            await self.process_message(m)
                        finally:
                            self._semaphore.release()

                    t = asyncio.create_task(_run_and_release())
                    self._in_flight.add(t)
                    t.add_done_callback(self._in_flight.discard)
        finally:
            await self.record_heartbeat("draining")
            if self._in_flight:
                await asyncio.gather(*self._in_flight, return_exceptions=True)
            await self.record_heartbeat("stopped")
            logger.info("Worker %s stopped cleanly.", self.worker_id)

    def stop(self) -> None:
        """Signal worker loop to stop gracefully."""
        self._stop_event.set()


async def run_worker_main(settings: Settings | None = None) -> None:
    """Bootstrap and run standalone durable worker process."""
    cfg = settings or get_settings()
    await init_db()
    queue = create_task_queue(cfg)
    github_client = GitHubClient(
        token=cfg.github_token,
        base_url=cfg.github_api_base_url,
        timeout=cfg.github_timeout_seconds,
    )
    await github_client.start()
    orchestrator = JobOrchestrator(
        session_factory=AsyncSessionLocal,
        github_client=github_client,
        task_queue=queue,
    )
    worker = WorkerExecutor(
        session_factory=AsyncSessionLocal,
        task_queue=queue,
        orchestrator=orchestrator,
        concurrency=cfg.worker_concurrency,
        lease_seconds=cfg.worker_lease_seconds,
        heartbeat_interval_seconds=cfg.worker_heartbeat_interval_seconds,
        outbox_poll_interval_seconds=cfg.outbox_poll_interval_seconds,
        retry_policy=RetryPolicy(
            max_attempts=cfg.task_max_attempts,
            base_delay_seconds=cfg.task_retry_base_seconds,
            max_delay_seconds=cfg.task_retry_max_seconds,
        ),
    )

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, worker.stop)
            except NotImplementedError:
                pass

    try:
        await worker.run_forever()
    finally:
        await queue.close()
        await github_client.close()
        await dispose_db()


if __name__ == "__main__":
    asyncio.run(run_worker_main())
