# Implementation Roadmap (Phases 0–14)

**Status:** Phase 1 Complete — **Awaiting User Approval to Begin Phase 2**  
**Latest Verified:** **578 tests passing** | Ruff & Mypy (`strict = true`, 39 source files) clean

---

## Sequencing & Priority Overview

1. **Immediate Prerequisite / Phase 1 (Production Backend Foundation):** PostgreSQL (`asyncpg`) + SQLite dev compatibility, Alembic migrations, optimistic locking, correlation IDs, `/api/v1` + liveness/readiness probes, and wiring `clone_repository` / `push_branch` (Stage 3 of Git integration) + `get_llm_client` `base_url` fix + `recover_interrupted_jobs` fix.
2. **Phase 2 (Distributed Job Orchestration):** Durable Redis-backed worker queue (evaluating ARQ vs. Dramatiq — ARQ recommended for native `asyncio` compatibility with existing `JobOrchestrator`), leases, heartbeats, stale-job recovery, backoff + DLQ, and cross-worker cancellation.
3. **Phase 3 (Advanced Codebase Intelligence):** Incremental content-hash indexing, BM25 + embedding hybrid retrieval, import/symbol dependency graph, Tree-sitter evaluation, and pluggable vector store (`pgvector` + offline mode).
4. **Phase 4 (Advanced Agentic Intelligence):** Specialized stage contracts, immutable plan/commit/diff approval binding, failure classification, repeated-failure detection, patch-size & token/execution budgets.
5. **Phase 5 (Multi-Provider LLM Gateway):** OpenAI, Anthropic, Gemini, Ollama, and Mock adapters; per-stage model routing; 429/timeout retries, circuit breakers, privacy-respecting fallback, token/cost accounting.
6. **Phase 6 (Security Hardening):** Symlink/submodule/repo-size guards, patch/secret/SAST/dependency scanning, real Docker sandbox verification tests, adversarial prompt-injection & escape tests.
7. **Phase 7 (Authentication & Authorization):** GitHub OAuth/OIDC, RBAC (`Administrator`, `Developer`, `Reviewer`, `Observer`), repo-level authorization, job ownership, rate limiting, audit log.
8. **Phase 8 (GitHub-Native Integration):** GitHub App installation tokens, signed webhook ingestion + delivery deduplication, label triggers, issue/PR status comments, stale-base detection, draft PRs.
9. **Phase 9 (Observability & AI Evaluation):** OpenTelemetry tracing, structured JSON logging with secret redaction, Prometheus metrics, Grafana dashboards, optional Langfuse.
10. **Phase 10 (Real-World Benchmarking):** Offline CI micro-benchmark + SWE-bench Lite adapter, fail-to-pass/pass-to-pass verification, `docs/BENCHMARK_RESULTS.md`.
11. **Phase 11 (Next.js Dashboard):** App Router + TypeScript + Tailwind UI with SSE live updates, plan/diff/logs/security/PR approval flows, cost & benchmark views.
12. **Phase 12 (CI/CD & Deployment):** Multi-stage Dockerfiles, Docker Compose (`api`, `worker`, `postgres`, `redis`, `frontend`, `prometheus`, `grafana`), GitHub Actions CI + security/SBOM workflows.
13. **Phase 13 (Testing & Reliability):** ≥90% meaningful backend coverage, Postgres/migration/concurrency/crash/security/load tests.
14. **Phase 14 (Documentation & DX):** Updated `README.md`, ADRs, `SECURITY.md`, `CHANGELOG.md`, API/deployment/troubleshooting guides, offline demo.

---

## Proposed Phase 1 Breakdown (Next Step Upon Approval)

| Task | Scope | Acceptance Criteria |
| :--- | :--- | :--- |
| **1.1** | Wire Git `clone_repository` & `push_branch` via `GitAskpassSession` + fix `get_llm_client` `base_url` & `recover_interrupted_jobs` | Planning indexes real cloned repo; PR creation pushes branch via Askpass; `LLM_API_BASE_URL` honored; interrupted state preserved in `error_message`. |
| **1.2** | Dual PostgreSQL (`asyncpg`) + SQLite (`aiosqlite`) engine config + pooling + Alembic setup | `Settings` accepts `postgresql+asyncpg://` and `sqlite+aiosqlite:///`; `alembic upgrade head` creates schema cleanly. |
| **1.3** | Optimistic locking (`version` column on `Job`) + transaction-safe state transitions + idempotency keys | Concurrent `approve`/`cancel`/`execute` returns `409 Conflict` instead of overwriting; duplicate `Idempotency-Key` replays safely. |
| **1.4** | `/api/v1` versioned router (preserving `/jobs` compatibility), structured error handler, correlation IDs, `/health/live` & `/health/ready` | Every response includes `X-Correlation-ID`; `/health/ready` verifies DB connectivity; unified `ErrorResponse` JSON on unhandled/HTTP errors. |
| **1.5** | Phase 1 unit & migration tests | All existing 563+ tests pass plus new migration, locking, idempotency, readiness, and clone/push tests; Ruff & strict Mypy clean. |
| **2.0** | Phase 2 distributed orchestration | Durable SQL outbox (`TaskDispatch`), `RedisTaskQueue` + `InMemoryTaskQueue`, separate `WorkerExecutor` process, `LeaseManager` fencing tokens, `RetryPolicy` + `DeadLetterTask` + replay, `CancellationManager`, and Alembic `0003` migration. |
