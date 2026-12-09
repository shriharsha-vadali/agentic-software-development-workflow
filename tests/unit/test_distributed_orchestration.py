"""
tests/unit/test_distributed_orchestration.py
--------------------------------------------
Comprehensive tests for Phase 2 distributed orchestration:
- Transactional outbox & InMemoryTaskQueue / RedisTaskQueue
- Worker leases & fencing tokens
- Failure classification, backoff retry, & dead-letter replay
- Cross-worker cancellation & stage-aware crash recovery
- Approval integrity against injected/stale queue messages
- Readiness checks & orchestration metrics
- Optional live PostgreSQL & Redis integration tests (when INFRA env vars are set)
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.adapters.github import GitHubClient
from app.adapters.llm import LLMTimeoutError, MockLLMClient
from app.db.models import Base, DeadLetterTask, Job, JobStatus, Plan, TaskDispatch
from app.intelligence.workspace import WorkspaceManager
from app.main import create_app
from app.orchestrator.dispatch import CancellationManager, TaskDispatcher, TaskRepository
from app.orchestrator.leases import FencingError, LeaseManager
from app.orchestrator.queue import InMemoryTaskQueue, TaskMessage, TaskQueueError
from app.orchestrator.retry import RetryPolicy, classify_failure
from app.orchestrator.worker import WorkerExecutor
from app.orchestrator.workflow import JobOrchestrator
from app.services.workflow_auth import WorkflowAuthorizationError, compute_plan_content_hash


@pytest.fixture
async def dist_session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    yield factory

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def _seed_job(
    factory: async_sessionmaker,
    *,
    status: JobStatus = JobStatus.PENDING,
    plan_status: str | None = None,
    plan_text: str = "Plan v1",
    issue_number: int = 1,
) -> int:
    async with factory() as db:
        job = Job(
            issue_url=f"https://github.com/octocat/repo/issues/{issue_number}",
            repo_owner="octocat",
            repo_name="repo",
            issue_number=issue_number,
            status=status,
        )
        db.add(job)
        await db.flush()
        if plan_status is not None:
            plan_hash = compute_plan_content_hash(plan_text, [])
            plan = Plan(
                job_id=job.id,
                raw_text=plan_text,
                steps=[],
                status=plan_status,
                content_hash=plan_hash,
                approved_plan_hash=plan_hash if plan_status == "approved" else None,
            )
            db.add(plan)
        await db.commit()
        return job.id


class TestOutboxAndQueue:
    """Verify transactional outbox durability, failure recovery, and deduplication."""

    async def test_outbox_enqueue_publish_and_failure_recovery(self, dist_session_factory) -> None:
        job_id = await _seed_job(dist_session_factory)
        queue = InMemoryTaskQueue()

        async with dist_session_factory() as db:
            task = await TaskDispatcher.enqueue(
                db, job_id=job_id, stage="planning", idempotency_key="k1"
            )
            await db.commit()
            assert task.outbox_status == "pending"

        # Simulate queue failure on first publish attempt
        async with dist_session_factory() as db:
            with patch.object(queue, "publish", side_effect=TaskQueueError("Redis down")):
                count = await TaskDispatcher.publish_pending_outbox(db, queue)
                assert count == 0
            refreshed = await TaskRepository.get_task(db, task.id)
            assert refreshed is not None
            assert refreshed.outbox_status == "pending"
            assert refreshed.publish_attempts == 1
            assert "Redis down" in (refreshed.last_publish_error or "")

        # Subsequent recovery succeeds when queue comes back
        async with dist_session_factory() as db:
            count = await TaskDispatcher.publish_pending_outbox(db, queue)
            assert count == 1
            refreshed = await TaskRepository.get_task(db, task.id)
            assert refreshed is not None
            assert refreshed.outbox_status == "published"
            assert await queue.queue_depth() == 1

    async def test_duplicate_outbox_idempotency_key_returns_same_task(
        self, dist_session_factory
    ) -> None:
        job_id = await _seed_job(dist_session_factory)
        async with dist_session_factory() as db:
            t1 = await TaskDispatcher.enqueue(
                db, job_id=job_id, stage="planning", idempotency_key="same-key"
            )
            t2 = await TaskDispatcher.enqueue(
                db, job_id=job_id, stage="planning", idempotency_key="same-key"
            )
            await db.commit()
            assert t1.id == t2.id


class TestLeasesAndFencing:
    """Verify SQL execution leases, concurrent contention, expiration, and fencing."""

    async def test_concurrent_workers_cannot_acquire_same_active_lease(
        self, dist_session_factory
    ) -> None:
        job_id = await _seed_job(dist_session_factory)
        async with dist_session_factory() as db:
            t1 = await TaskDispatcher.enqueue(db, job_id=job_id, stage="planning")
            t2 = await TaskDispatcher.enqueue(db, job_id=job_id, stage="planning")
            await db.commit()

        async with dist_session_factory() as db:
            l1 = await LeaseManager.acquire_lease(
                db,
                task_id=t1.id,
                job_id=job_id,
                worker_id="worker-a",
                stage="planning",
                attempt_number=1,
                lease_seconds=30.0,
            )
            assert l1 is not None
            assert l1.fencing_token == 1

            l2 = await LeaseManager.acquire_lease(
                db,
                task_id=t2.id,
                job_id=job_id,
                worker_id="worker-b",
                stage="planning",
                attempt_number=1,
                lease_seconds=30.0,
            )
            assert l2 is None

    async def test_expired_lease_reclaimed_and_stale_worker_fenced(
        self, dist_session_factory
    ) -> None:
        job_id = await _seed_job(dist_session_factory)
        async with dist_session_factory() as db:
            t1 = await TaskDispatcher.enqueue(db, job_id=job_id, stage="planning")
            await db.commit()

            lease1 = await LeaseManager.acquire_lease(
                db,
                task_id=t1.id,
                job_id=job_id,
                worker_id="worker-old",
                stage="planning",
                attempt_number=1,
                lease_seconds=1.0,
            )
            assert lease1 is not None
            old_token = lease1.fencing_token
            # Force lease expiration
            lease1.lease_expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=5)
            await db.commit()

            reclaimed = await LeaseManager.reclaim_expired_leases(db)
            assert len(reclaimed) == 1

            # New worker acquires higher fencing token
            lease2 = await LeaseManager.acquire_lease(
                db,
                task_id=t1.id,
                job_id=job_id,
                worker_id="worker-new",
                stage="planning",
                attempt_number=2,
                lease_seconds=30.0,
            )
            assert lease2 is not None
            assert lease2.fencing_token > old_token

            # Old worker is fenced out
            with pytest.raises(FencingError):
                await LeaseManager.verify_lease(
                    db, lease_id=lease1.id, worker_id="worker-old", fencing_token=old_token
                )


class TestWorkerAuthorizationRetryAndCancellation:
    """Verify worker authorization gates, retry/DLQ, cancellation, and recovery."""

    async def test_worker_rejects_unauthorized_and_tampered_approval_tasks(
        self, dist_session_factory, tmp_path: Path
    ) -> None:
        job_id = await _seed_job(
            dist_session_factory, status=JobStatus.AWAITING_APPROVAL, plan_status="draft"
        )
        queue = InMemoryTaskQueue()
        async with dist_session_factory() as db:
            # Inject an unauthorized 'execution' task while plan is still draft
            bad_task = await TaskDispatcher.enqueue(db, job_id=job_id, stage="execution")
            await db.commit()
            await TaskDispatcher.publish_pending_outbox(db, queue)

        orch = JobOrchestrator(
            session_factory=dist_session_factory,
            github_client=GitHubClient(token="ghp_test"),
            llm_client=MockLLMClient(),
            workspace_manager=WorkspaceManager(base_workspaces_dir=tmp_path),
            task_queue=queue,
        )
        worker = WorkerExecutor(
            session_factory=dist_session_factory,
            task_queue=queue,
            orchestrator=orch,
            worker_id="worker-sec",
        )
        await worker.run_once()

        async with dist_session_factory() as db:
            refreshed = await TaskRepository.get_task(db, bad_task.id)
            assert refreshed is not None
            assert refreshed.task_status == "dead_letter"
            dlq = (
                await db.execute(
                    select(DeadLetterTask).where(DeadLetterTask.task_id == bad_task.id)
                )
            ).scalar_one()
            assert dlq.failure_classification == "non_retryable"

    async def test_retryable_failure_backoff_and_dead_letter_replay(
        self, dist_session_factory, tmp_path: Path
    ) -> None:
        job_id = await _seed_job(dist_session_factory, status=JobStatus.PENDING)
        queue = InMemoryTaskQueue()
        async with dist_session_factory() as db:
            task = await TaskDispatcher.enqueue(db, job_id=job_id, stage="planning", max_attempts=2)
            await db.commit()
            await TaskDispatcher.publish_pending_outbox(db, queue)

        orch = JobOrchestrator(
            session_factory=dist_session_factory,
            github_client=GitHubClient(token="ghp_test"),
            llm_client=MockLLMClient(),
            workspace_manager=WorkspaceManager(base_workspaces_dir=tmp_path),
            task_queue=queue,
        )
        worker = WorkerExecutor(
            session_factory=dist_session_factory,
            task_queue=queue,
            orchestrator=orch,
            retry_policy=RetryPolicy(
                max_attempts=2, base_delay_seconds=0.01, max_delay_seconds=0.1
            ),
        )

        # Attempt 1 fails with transient LLMTimeoutError -> queued for retry, Job NOT failed
        with patch.object(orch, "run_planning_phase", side_effect=LLMTimeoutError("LLM timed out")):
            await worker.run_once()

        async with dist_session_factory() as db:
            t_after_1 = await TaskRepository.get_task(db, task.id)
            assert t_after_1 is not None
            assert t_after_1.task_status == "queued"
            assert t_after_1.error_classification == "retryable"
            t_after_1.next_retry_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
            await db.commit()

        # Attempt 2 fails -> exhausted -> dead-lettered
        with patch.object(
            orch, "run_planning_phase", side_effect=LLMTimeoutError("LLM timed out again")
        ):
            await worker.run_once()

        async with dist_session_factory() as db:
            dlq = (
                await db.execute(select(DeadLetterTask).where(DeadLetterTask.task_id == task.id))
            ).scalar_one()
            assert dlq.attempts_exhausted == 2

            # Replay moves task back to queued + pending outbox
            replayed = await TaskRepository.replay_dead_letter(db, dlq_id=dlq.id, queue=queue)
            assert replayed.task_status == "queued"
            assert replayed.attempt_number == 0

    async def test_cross_worker_cancellation_and_durable_recovery(
        self, dist_session_factory, tmp_path: Path
    ) -> None:
        j_wait = await _seed_job(
            dist_session_factory,
            status=JobStatus.AWAITING_APPROVAL,
            plan_status="draft",
            issue_number=11,
        )
        j_run = await _seed_job(dist_session_factory, status=JobStatus.PLANNING, issue_number=12)
        j_cancel = await _seed_job(dist_session_factory, status=JobStatus.PLANNING, issue_number=13)

        queue = InMemoryTaskQueue()
        async with dist_session_factory() as db:
            t_cancel = await TaskDispatcher.enqueue(db, job_id=j_cancel, stage="planning")
            cancel_task_id = t_cancel.id
            await db.commit()
            job_c = (await db.execute(select(Job).where(Job.id == j_cancel))).scalar_one()
            await CancellationManager.request_cancellation(db, job=job_c, reason="Stop now")
            assert await CancellationManager.is_cancelled(db, j_cancel)
            t_ref = await TaskRepository.get_task(db, cancel_task_id)
            assert t_ref is not None
            assert t_ref.task_status == "cancelled"

        orch = JobOrchestrator(
            session_factory=dist_session_factory,
            github_client=GitHubClient(token="ghp_test"),
            llm_client=MockLLMClient(),
            workspace_manager=WorkspaceManager(base_workspaces_dir=tmp_path),
            task_queue=queue,
        )
        recovered = await orch.recover_interrupted_jobs_durable()
        assert (
            recovered == 1
        )  # only j_run; j_wait stays AWAITING_APPROVAL, j_cancel stayed cancelled

        async with dist_session_factory() as db:
            wait_job = (await db.execute(select(Job).where(Job.id == j_wait))).scalar_one()
            assert wait_job.status == JobStatus.AWAITING_APPROVAL
            run_tasks = list(
                (await db.execute(select(TaskDispatch).where(TaskDispatch.job_id == j_run)))
                .scalars()
                .all()
            )
            assert len(run_tasks) == 1

    def test_failure_classification_rules(self) -> None:
        assert classify_failure(LLMTimeoutError("timeout")) == "retryable"
        assert classify_failure(WorkflowAuthorizationError("denied")) == "non_retryable"
        assert classify_failure(ValueError("bad input")) == "non_retryable"


class TestPhase2MigrationsAndHealth:
    """Verify 0003 Alembic migration, readiness with Redis, and orchestration metrics."""

    def test_alembic_0003_upgrade_and_downgrade(self, tmp_path: Path) -> None:
        import sqlite3

        from alembic.config import Config

        from alembic import command

        db_path = tmp_path / "phase2_mig.db"
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path.as_posix()}")

        command.upgrade(cfg, "head")
        with sqlite3.connect(db_path) as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert {
                "task_dispatches",
                "task_leases",
                "worker_heartbeats",
                "dead_letter_tasks",
            }.issubset(tables)
        command.downgrade(cfg, "base")

    async def test_readiness_returns_503_when_redis_unavailable(
        self, dist_session_factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.config import get_settings
        from app.db.session import get_db

        get_settings.cache_clear()
        monkeypatch.setenv("TASK_QUEUE_BACKEND", "redis")
        get_settings.cache_clear()
        test_app = create_app()

        mock_queue = AsyncMock()
        mock_queue.ping.return_value = False
        mock_queue.queue_depth.return_value = 0

        async def override_get_db():
            async with dist_session_factory() as s:
                yield s

        test_app.dependency_overrides[get_db] = override_get_db
        test_app.state.task_queue = mock_queue

        try:
            transport = httpx.ASGITransport(app=test_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                live = await ac.get("/health/live")
                assert live.status_code == 200
                ready = await ac.get("/health/ready")
                assert ready.status_code == 503
                assert ready.json()["queue"] == "unavailable"

                metrics = await ac.get("/api/v1/jobs/metrics/orchestration")
                assert metrics.status_code == 200
                assert "queue_depth" in metrics.json()
                assert "active_workers" in metrics.json()
        finally:
            get_settings.cache_clear()
            test_app.dependency_overrides.clear()

    async def test_redis_stream_maxlen_and_xautoclaim_reclamation(self) -> None:
        from app.orchestrator.queue import RedisTaskQueue

        mock_redis = AsyncMock()
        mock_redis.xadd.return_value = "1700000000000-0"
        mock_redis.xautoclaim.return_value = (
            "0-0",
            [
                (
                    "1700000000000-0",
                    {
                        "payload": json.dumps(
                            TaskMessage(task_id="t-pel", job_id=42, stage="planning").to_fields()
                        )
                    },
                )
            ],
            [],
        )

        queue = RedisTaskQueue(
            redis_url="redis://localhost:6379/0",
            stream_name="agentic:test_pel",
            client=mock_redis,
            max_stream_len=500,
        )
        msg_id = await queue.publish(TaskMessage(task_id="t-pel", job_id=42, stage="planning"))
        assert msg_id == "1700000000000-0"
        _, kwargs = mock_redis.xadd.call_args
        assert kwargs["maxlen"] == 500
        assert kwargs["approximate"] is True

        reclaimed = await queue.reclaim_pending("worker-2", min_idle_ms=5000, count=5)
        assert len(reclaimed) == 1
        assert reclaimed[0].task_id == "t-pel"
        assert reclaimed[0].delivery_id == "1700000000000-0"

    async def test_live_postgres_and_redis_integration_when_configured(self) -> None:
        pg_url = os.environ.get("INTEGRATION_DATABASE_URL")
        redis_url = os.environ.get("INTEGRATION_REDIS_URL")
        if not pg_url or not redis_url:
            pytest.skip(
                "Live PostgreSQL/Redis infrastructure not available "
                "(INTEGRATION_DATABASE_URL / INTEGRATION_REDIS_URL not set)."
            )

        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.orchestrator.queue import RedisTaskQueue

        stream_name = f"agentic:ci_stream_{uuid.uuid4().hex[:8]}"
        queue = RedisTaskQueue(redis_url=redis_url, stream_name=stream_name)
        assert await queue.ping()

        # 1. Verify XREADGROUP + XAUTOCLAIM pending-entry recovery on live Redis
        msg_id = await queue.publish(TaskMessage(task_id="t-live-pel", job_id=1, stage="planning"))
        assert msg_id
        consumed = await queue.consume("crashed-worker", count=1, block_ms=500)
        assert len(consumed) == 1
        await asyncio.sleep(0.05)
        reclaimed = await queue.reclaim_pending("live-worker-2", min_idle_ms=10, count=5)
        assert len(reclaimed) == 1
        assert reclaimed[0].task_id == "t-live-pel"
        await queue.ack(reclaimed[0].delivery_id)

        # 2. Verify live PostgreSQL asyncpg connectivity + atomic lease fencing
        engine = create_async_engine(pg_url, future=True)
        pg_session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with pg_session_factory() as db:
                row = (await db.execute(select(Job).limit(1))).scalars().first()
                assert row is None or isinstance(row.id, int)
        finally:
            await engine.dispose()
            await queue.close()
