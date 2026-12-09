# Failure Recovery & Resilience Guide

This document details failure classification, bounded retries, dead-letter handling, cross-worker cancellation, and crash recovery in Phase 2.

## Failure Classification & Retry Policy

`app/orchestrator/retry.py` classifies stage exceptions into `"retryable"` or `"non_retryable"`:

| Failure Class | Examples | Worker Action | Job State Impact |
| :--- | :--- | :--- | :--- |
| `retryable` | `LLMTimeoutError`, `LLMRateLimitError`, `GitHubAPIError`, `httpx.TimeoutException`, `ConnectionError`, `OSError` | Exponential backoff (`base_delay * 2^(attempt-1)` capped at `max_delay`), task stays `queued` until `next_retry_at` | `Job` remains in active stage until attempts exhaust |
| `non_retryable` | `WorkflowAuthorizationError`, `FencingError`, `ValueError`, `ValidationError`, permanent domain errors | Immediate dead-letter (`DeadLetterTask`) without retry | `Job` transitions to `FAILED` (except `FencingError` from stale worker) |
| Exhausted `retryable` | `attempt_number >= max_attempts` | Moved to `DeadLetterTask` (`task_status = "dead_letter"`) | `Job` transitions to `FAILED` with exhaustion summary |

## Task Execution & Recovery State Flow

```mermaid
flowchart TD
    Queued["TaskDispatch: queued"] -->|"Worker claims + acquires lease"| Running["TaskDispatch: running"]
    Running -->|"Stage succeeds & lease valid"| Completed["TaskDispatch: completed"]
    Running -->|"Lease expired / heartbeat missed"| Reclaimed["LeaseManager.reclaim_expired_leases"]
    Reclaimed -->|"Re-queued + republished"| Queued
    Running -->|"Retryable error & attempts < max"| Backoff["TaskDispatch: queued (next_retry_at set)"]
    Backoff -->|"Due poll"| Queued
    Running -->|"Non-retryable or attempts exhausted"| DLQ["DeadLetterTask (dead_letter)"]
    DLQ -->|"POST /api/v1/jobs/dlq/{id}/replay"| Queued
```

## Stage-Aware Durable Crash Recovery

`JobOrchestrator.recover_interrupted_jobs_durable()` inspects non-terminal jobs on startup without re-running completed stages or bypassing human gates:
- **`PENDING` / `PLANNING`:** Enqueues `"planning"` if no active `TaskDispatch` exists.
- **`AWAITING_APPROVAL` / `APPROVED`:** Never auto-executes; waits for human approval (`POST /jobs/{id}/approve`) or explicit execution trigger (`POST /jobs/{id}/execute`).
- **`CODING` / `TESTING`:** Enqueues `"execution"` if no active `TaskDispatch` exists.
- **`CREATING_PR`:** Enqueues `"pr_creation"` only if `pr_approved` is `True`.
- **Cancelled jobs (`cancellation_requested=True`):** Never recovered or re-enqueued.

## Cross-Worker Cancellation

`CancellationManager.request_cancellation(db, job=job, reason=...)` provides durable cancellation across API and worker processes:
1. Sets `Job.cancellation_requested = True`, `cancellation_reason`, and `cancelled_at`.
2. Marks queued/running `TaskDispatch` rows for the job as `"cancelled"`.
3. Fences active `TaskLease` rows (`status = "fenced"`) so in-flight workers fail `verify_lease` before committing side effects.
4. Atomically transitions `Job.status` to `FAILED` via `JobStateMachine.atomic_transition`.
5. Workers also check `CancellationManager.is_cancelled` between stage steps and abort cleanly on cancellation.

## Operational Recovery Procedures

- **Inspecting Dead-Lettered Tasks:** Query `GET /api/v1/jobs/metrics/orchestration` or inspect `dead_letter_tasks` for `failure_classification`, `error_message`, and `attempts_exhausted`.
- **Replaying a Dead-Letter Task:** After resolving the upstream cause (e.g., GitHub token rotation or transient outage), call `POST /api/v1/jobs/dlq/{dlq_id}/replay` to reset `attempt_number = 0`, `task_status = "queued"`, and `outbox_status = "pending"`.
- **Reclaiming Stalled Worker Leases & Redis Pending Entries:** `WorkerExecutor` periodically invokes `LeaseManager.reclaim_expired_leases(db)` to fence expired SQL leases and re-enqueue their tasks, and calls `TaskQueueBackend.reclaim_pending(...)` (`RedisTaskQueue` `XAUTOCLAIM`) to recover messages abandoned in a crashed consumer's Redis Pending Entries List (e.g. crash before SQL lease acquisition or before `XACK`). `RedisTaskQueue.publish` also bounds stream growth with `maxlen=10_000` (`approximate=True`).
