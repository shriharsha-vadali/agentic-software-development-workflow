# Revised Gap-Driven Implementation Roadmap

**Audit Date:** 2026-12-08  
**Recommendation:** **Option E — Replace the remaining linear 3–14 sequence with a consolidated, gap-driven sequence** (preserving Phases 0–2, verifying live infra first, and extending existing modules rather than rebuilding).

---

## Why Not Blindly Start Phase 3?

1. **Unverified Live Infrastructure:** Phase 1 PostgreSQL (`asyncpg`), Phase 2 `RedisTaskQueue` Streams, and Phase 6 `DockerExecutionBackend` have not yet been verified against live Docker/Postgres/Redis services.
2. **High-ROI Backend Gaps:** Before building a Next.js UI (Phase 11) or multi-tenant RBAC (Phase 7), the agentic core needs LLM 429 retries/token budgets (Phase 5), BM25/dependency-graph retrieval + critic/loop-stall protection (Phases 3–4), and symlink/secret-scan hardening (Phase 6).

---

## Consolidated Gap-Driven Milestones

| Priority | Milestone | Original Phases | Reuse Existing | Missing Requirements | Target Files | Acceptance Criteria |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **P0 (Completed in CI / Fix Pending Push)** | **M1: Live Infrastructure & CI Verification** | Phases 1, 2, 6, 12 | `.github/workflows/ci.yml`, `docker-compose.yml`, `DockerExecutionBackend`, `RedisTaskQueue` | CI `integration-postgres-redis` passed on `602825e`; Linux `mypy` defect in `git_service.py` fixed locally; Docker daemon unavailable locally | `.github/workflows/ci.yml`, `app/services/git_service.py`, `docs/LIVE_INFRASTRUCTURE_VERIFICATION.md` | Postgres 16 + Redis 7 verified in CI; Linux & Win32 Mypy clean; real Docker execution pending Docker availability |
| **P1** | **M2: LLM Resilience, Cost Tracking & Multi-Provider** | Phase 5 + Phase 4 budgets | `app/adapters/llm.py`, `app/core/config.py` | 429/timeout exponential backoff, circuit breaker, token & cost tracking per `Job`, per-job budget enforcement, optional Anthropic/Gemini adapters | `app/adapters/llm.py`, `app/db/models.py`, `app/orchestrator/workflow.py` | Transient 429s retried; token/cost persisted; jobs halt cleanly on budget cap |
| **P1** | **M3: Security Hardening (Symlinks, Submodules & Patch Scanning)** | Phase 6 | `workspace.py`, `git_service.py`, `coder.py`, `git_credentials.py` | Symlink escape check in `resolve_safe_path`, `.gitmodules` rejection, pre-PR secret/SAST regex & entropy scan on generated diffs | `app/intelligence/workspace.py`, `app/intelligence/coder.py`, `app/services/git_service.py` | Adversarial symlink/submodule/secret-leak tests pass |
| **P2** | **M4: Retrieval & Agentic Repair Upgrades** | Phases 3 & 4 | `parser.py`, `chunker.py`, `retriever.py`, `context_builder.py`, `repair.py` | Incremental SHA-256 file index cache, BM25 IDF scoring, Python import dependency graph, tokenizer-aware context budget, repeated-failure stall detector + critic check | `app/intelligence/*`, `app/execution/repair.py` | Measurable retrieval & repair-loop improvement on offline benchmark |
| **P2** | **M5: Observability & Telemetry** | Phase 9 | `main.py` (`X-Correlation-ID`), `api/jobs.py` (`/metrics/orchestration`) | Structured JSON logging with secret redaction, Prometheus `/metrics`, OpenTelemetry spans across API + `WorkerExecutor` | `app/main.py`, `app/orchestrator/worker.py`, `app/api/health.py` | JSON logs + `/metrics` verified in tests |
| **P3** | **M6: GitHub-Native Webhooks & Status Feedback** | Phase 8 | `adapters/github.py`, `pr_service.py`, `idempotency.py` | Signed webhook endpoint (`X-Hub-Signature-256`), event delivery deduplication, issue/PR status comments, Check Run updates | `app/api/webhooks.py`, `app/adapters/github.py` | Replay/invalid-signature webhook tests pass |
| **P3** | **M7: Offline & Real-Issue Benchmarking** | Phases 10 & 13 | `tests/integration/test_end_to_end_workflow.py`, `MockLLMClient` | Retrieval precision/recall eval, offline micro-benchmark suite, SWE-bench Lite adapter, `pytest-cov` coverage gate (`>=85%`) | `tests/benchmarks/*`, `pyproject.toml`, `docs/BENCHMARK_RESULTS.md` | Reproducible benchmark report generated |
| **P4 (Optional / SaaS)** | **M8: Multi-User Auth/RBAC & Dashboard UI** | Phases 7, 11, 14 | `app/core/auth.py`, `app/api/jobs.py` (`/api/v1`) | OAuth/JWT, RBAC roles, audit log table, Next.js dashboard, final runbooks | `app/core/auth.py`, `frontend/*`, `docs/*` | Multi-user isolation & UI approval flow verified |
