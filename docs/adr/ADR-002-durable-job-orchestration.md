# ADR-002: Durable Job Orchestration & Queue Transport Selection

**Status:** Accepted  
**Date:** 2026-12-08  
**Phase:** Phase 2A — Distributed Job Orchestration

---

## 1. Context

In Phase 1, `JobOrchestrator` (`app/orchestrator/workflow.py`) launched background planning and execution via in-process `asyncio.create_task()` tracked in `self._active_tasks`. That design has three production blockers:
1. In-flight tasks are lost on API process crash or restart.
2. Multiple API/worker processes cannot share `_active_tasks`, breaking horizontal scaling and cross-process cancellation (`POST /jobs/{id}/cancel`).
3. Long-running LLM, Git, and Docker test workloads compete with HTTP request-handling event loops.

---

## 2. Evaluated Options

| Criterion | `redis.asyncio` Streams + SQL Outbox (Selected) | ARQ | Taskiq | Celery | Dramatiq | Pure PostgreSQL (`SKIP LOCKED`) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Asyncio Native** | Yes (`redis.asyncio`) | Yes | Yes | No (sync workers) | No (sync threads) | Yes (`asyncpg`) |
| **Maintenance** | Active (official `redis-py`) | Slow / sparse | Active | Active | Active | N/A |
| **Python 3.11+ / Windows** | Full | Unix-centric signals | Good | Poor on Windows | Good | Full |
| **Authoritative State** | PostgreSQL/SQLite | Redis-centric | Broker-centric | Broker-centric | Broker-centric | PostgreSQL |
| **Custom Fencing & Leases** | First-class SQL fencing | Limited | Middleware only | Limited | Limited | First-class |
| **Operational Complexity** | Low (Redis + DB) | Low | Medium | High | Medium | Lowest (no Redis) |

---

## 3. Decision

We select **`redis.asyncio` (Redis Streams with Consumer Groups `XADD` / `XREADGROUP` / `XACK`)** as the durable message transport, paired with an **authoritative SQLAlchemy Outbox, Lease/Fencing, Retry, and Dead-Letter Store** in PostgreSQL (and SQLite for local dev/offline tests).

- **SQL is the single source of truth:** All job state (`jobs`), outbox dispatch records (`task_dispatches`), execution leases & fencing tokens (`task_leases`), worker heartbeats (`worker_heartbeats`), and dead-letter records (`dead_letter_tasks`) live in SQL.
- **Redis is the low-latency delivery transport:** Redis Streams deliver task notifications to worker processes. If Redis restarts or loses messages, the Outbox Reconciler re-publishes undispatched `task_dispatches` from SQL, and stale-lease recovery re-queues expired tasks.
- **No silent fallback:** In `production` (or when `TASK_QUEUE_BACKEND=redis`), if Redis is unavailable, readiness fails (`503`) and dispatch never silently falls back to in-process `asyncio.Task`s. An explicit `InMemoryTaskQueue` is provided only for `TASK_QUEUE_BACKEND=memory` (unit tests / offline local dev).

---

## 4. Consequences & Trade-Offs

- **Pros:** Zero sync/async impedance mismatch with `AsyncSession`, `httpx.AsyncClient`, and `SecureProcessRunner`; deterministic offline testing via `InMemoryTaskQueue`; strong fencing against stale workers via `Job.version` + `TaskLease.fencing_token`.
- **Trade-offs:** Requires running Redis alongside PostgreSQL in production; multi-host workers require shared workspace storage or workspace reconstruction from `base_commit_sha` + persisted `diff` artifacts (documented in `docs/DISTRIBUTED_ORCHESTRATION.md`).
