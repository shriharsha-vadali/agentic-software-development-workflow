# Distributed Job Orchestration

This document describes the Phase 2 distributed orchestration architecture for the **Agentic Software Development Workflow** platform.

## Architecture Overview

Phase 2 decouples HTTP API request handling from long-running workflow execution (`planning`, `execution`, `pr_creation`) using a **Transactional Outbox + Redis Streams + SQL Lease/Fencing** architecture.

```mermaid
flowchart LR
    Client["API Client"] --> API["FastAPI API Service (app/main.py)"]
    API -->|"1. Atomic DB Tx: State + TaskDispatch (pending)"| DB[("SQL DB (PostgreSQL / SQLite)")]
    API -->|"2. Outbox Publish"| Queue["Redis Streams / InMemoryTaskQueue"]
    Queue -->|"3. XREADGROUP Consumer"| Worker["Worker Process (app/orchestrator/worker.py)"]
    Worker -->|"4. Acquire Lease + Monotonic Fencing Token"| DB
    Worker -->|"5. Stage Execution + Fencing Check"| Repo["Git Workspace / Sandbox / GitHub"]
    Worker -->|"6. Heartbeat & Lease Renewal"| DB
    Worker -->|"7. Exhausted / Non-Retryable"| DLQ["DeadLetterTask (DLQ)"]
```

## Task Dispatch & Outbox Lifecycle

1. **Enqueue (`TaskDispatcher.enqueue`)**:
   - Inserts a `TaskDispatch` row with `outbox_status = "pending"`, `task_status = "queued"`, and a deterministic or caller-supplied `idempotency_key` inside the same database transaction as the `Job` state transition.
   - Prevents dual-write inconsistency: if the DB transaction rolls back, no task is ever published.
2. **Outbox Publication (`TaskDispatcher.publish_pending_outbox`)**:
   - Claims `pending` rows, publishes `TaskMessage` envelopes to `TaskQueueBackend` (`RedisTaskQueue` or `InMemoryTaskQueue`), and marks `outbox_status = "published"`.
   - On broker failure, increments `publish_attempts`, records `last_publish_error`, and leaves the record eligible for background outbox recovery.
3. **Worker Consumption (`WorkerExecutor`)**:
   - Runs as a separate process via `python -m app.orchestrator.worker` (with configurable `worker_concurrency`, `worker_lease_seconds`, `worker_heartbeat_interval_seconds`, and `outbox_poll_interval_seconds`).
   - Polls `publish_pending_outbox` and `reclaim_expired_leases`, consumes messages from `TaskQueueBackend`, and schedules due retry tasks.

## Execution Leases & Monotonic Fencing

To prevent split-brain execution when a worker stalls or crashes:
- `Job.execution_generation` increments monotonically whenever a lease is acquired (`LeaseManager.acquire_lease`).
- A `TaskLease` row records `worker_id`, `fencing_token`, `status = "active"`, and `expires_at`.
- Before committing stage outputs or external side effects (PR creation, branch push), workers verify lease validity via `LeaseManager.verify_lease(db, task_id, lease_id, fencing_token)`.
- Expired or superseded leases are fenced (`status = "fenced"`), raising `FencingError` if a stale worker attempts to commit.

## Workspace Reconstruction

Because API and worker processes may run on separate hosts or containers without shared ephemeral disks:
- `JobOrchestrator.ensure_workspace_ready` checks whether the job workspace exists on the worker's local disk.
- If missing (e.g., after worker restart or cross-host failover), it re-clones the target repository at the persisted `base_branch` / `base_commit_sha` and checks out or creates `branch_name` before resuming `execution` or `pr_creation`.

## Server-Side Approval & Authorization Integrity

Workers never trust queue message payloads for authorization:
- `execution` tasks re-validate `Job.status == JobStatus.APPROVED`, `Plan.status == "approved"`, and `Plan.approval_content_hash` against the persisted plan content.
- `pr_creation` tasks re-validate `Job.pr_approved == True` and `Job.pr_approval_content_hash`.

## Operational Endpoints & Configuration

- `GET /api/v1/health/ready` verifies database connectivity and, when `TASK_QUEUE_BACKEND=redis`, performs a `RedisTaskQueue.ping()` check (returning `503 Service Unavailable` if Redis is unreachable).
- `GET /api/v1/jobs/metrics/orchestration` returns live counts for `queued`, `running`, `dead_letter`, `pending_outbox`, `active_leases`, `active_workers`, and `queue_depth`.
- `POST /api/v1/jobs/dlq/{dlq_id}/replay` re-queues a `DeadLetterTask` for controlled administrative replay without bypassing server-side approval gates.

## Deployment Assumptions & Known Limitations

- **Production Queue Requirement:** `environment=production` enforces `task_queue_backend="redis"`. Unset `TASK_QUEUE_BACKEND` defaults to `"redis"` in `production` and `"memory"` in `development`/`test`/`staging`.
- **Single-Region Redis & SQL:** Assumes a reachable PostgreSQL instance (`postgresql+asyncpg://...`) and Redis 7+ Streams server in production.
- **Local Verification Status:** In the current local Windows workstation environment, `docker`, `psql`, and `redis-server` are not installed; live PostgreSQL/Redis integration tests are wired in `.github/workflows/ci.yml` (`postgres:16-alpine` + `redis:7-alpine`) and `tests/unit/test_distributed_orchestration.py` (`test_live_postgres_and_redis_integration_when_configured`).
