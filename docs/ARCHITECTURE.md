# Architecture Overview

**Last Updated:** 2026-12-08 (Phase 2 Complete)

---

## 1. Current Architecture (As-Built — Phase 2)

```mermaid
flowchart LR
    Client["HTTP Client / Operator"] -->|X-API-Key / Idempotency-Key / X-Correlation-ID| API["FastAPI (/api/v1/jobs + /jobs, /health/live, /health/ready)"]
    API -->|AsyncSession| DB[("SQLite (aiosqlite) or PostgreSQL (asyncpg) + Alembic (0003)")]
    API -->|IdempotencyService| Idem["idempotency_records"]
    API -->|TaskDispatcher Outbox| Outbox["task_dispatches -> RedisTaskQueue / InMemoryTaskQueue"]
    Outbox --> Worker["WorkerExecutor (app/orchestrator/worker.py)"]
    Worker -->|LeaseManager + Fencing Token| DB
    Worker --> Orch["JobOrchestrator (ensure_workspace_ready + stage execution)"]
    Orch --> SM["JobStateMachine (Optimistic Lock Job.version) + WorkflowAuthorizationPolicy"]
    Orch --> GH["GitHubClient (httpx.AsyncClient)"]
    Orch --> RAG["CodebaseIndexer + CodebaseRetriever + ContextBuilder"]
    Orch --> LLM["PlanningEngine / CodeGenerator -> OpenAILLMClient | MockLLMClient"]
    Orch --> Exec["RepairEngine -> SandboxRunner (DockerExecutionBackend | LocalSubprocessBackend)"]
    Orch --> GitSvc["GitWorkspaceService (clone + push via SecureProcessRunner & GitAskpassSession) + PullRequestService"]
```

### Module Inventory (Phase 1 Additions)

- **Migrations:** [`alembic.ini`](../alembic.ini), [`alembic/env.py`](../alembic/env.py), [`0001_initial_schema.py`](../alembic/versions/0001_initial_schema.py), [`0002_phase1_foundation.py`](../alembic/versions/0002_phase1_foundation.py) (safe adoption: inspect existing tables first; do not blindly `alembic stamp` without schema verification; `upgrade head` / `downgrade base` supported).
- **Idempotency:** [`app/services/idempotency.py`](../app/services/idempotency.py) (`IdempotencyService`, `IdempotencyRecord` model).
- **Health & Middleware:** [`app/api/health.py`](../app/api/health.py) (`/health`, `/health/live`, `/health/ready`), [`app/main.py`](../app/main.py) (`X-Correlation-ID`, `max_request_body_bytes` `413` guard, structured error handlers).

### Module Inventory

- **Application Root:** [`app/main.py`](../app/main.py) — `create_app()`, `lifespan()` managing `init_db()`, `app.state.github_client`, `app.state.orchestrator`, `recover_interrupted_jobs()`, `orchestrator.shutdown()`, `github_client.close()`, and `dispose_db()`.
- **Core & Auth:** [`app/core/config.py`](../app/core/config.py) (`Settings`, `get_settings()`), [`app/core/auth.py`](../app/core/auth.py) (`get_current_api_key`, `verify_api_key`).
- **Database:** [`app/db/models.py`](../app/db/models.py) (`Job`, `Plan`, `Artifact`, `JobStatus`), [`app/db/session.py`](../app/db/session.py) (`_build_engine`, `AsyncSessionLocal`, `get_db`).
- **API:** [`app/api/health.py`](../app/api/health.py), [`app/api/jobs.py`](../app/api/jobs.py), [`app/api/schemas.py`](../app/api/schemas.py).
- **Orchestrator:** [`app/orchestrator/state_machine.py`](../app/orchestrator/state_machine.py) (`JobStateMachine`, `VALID_JOB_TRANSITIONS`), [`app/orchestrator/workflow.py`](../app/orchestrator/workflow.py) (`JobOrchestrator`).
- **Adapters:** [`app/adapters/github.py`](../app/adapters/github.py) (`GitHubClient`), [`app/adapters/llm.py`](../app/adapters/llm.py) (`BaseLLMClient`, `OpenAILLMClient`, `MockLLMClient`).
- **Intelligence / RAG:** [`app/intelligence/`](../app/intelligence/) (`workspace.py`, `parser.py`, `chunker.py`, `indexer.py`, `retriever.py`, `context_builder.py`, `planner.py`, `coder.py`).
- **Execution:** [`app/execution/runner.py`](../app/execution/runner.py) (`SandboxRunner`, `DockerExecutionBackend`, `LocalSubprocessBackend`), [`app/execution/repair.py`](../app/execution/repair.py) (`RepairEngine`).
- **Services:** [`app/services/`](../app/services/) (`issue_ingestion.py`, `approval.py`, `workflow_auth.py`, `pr_service.py`, `git_service.py`, `git_credentials.py`).

### State Machine (`JobStatus`)

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> FETCHING_ISSUE
    FETCHING_ISSUE --> INDEXING_CODEBASE
    FETCHING_ISSUE --> PLANNING
    INDEXING_CODEBASE --> PLANNING
    PLANNING --> AWAITING_APPROVAL
    AWAITING_APPROVAL --> GENERATING_CODE: Human Approved
    AWAITING_APPROVAL --> PLANNING: Human Rejected (with feedback)
    GENERATING_CODE --> RUNNING_TESTS
    RUNNING_TESTS --> GENERATING_CODE: Repair Retry
    RUNNING_TESTS --> OPENING_PR: Tests Passed (exit_code == 0)
    OPENING_PR --> COMPLETED: Human PR Authorized
    PENDING --> FAILED
    FETCHING_ISSUE --> FAILED
    INDEXING_CODEBASE --> FAILED
    PLANNING --> FAILED
    AWAITING_APPROVAL --> FAILED
    GENERATING_CODE --> FAILED
    RUNNING_TESTS --> FAILED
    OPENING_PR --> FAILED
```

---

## 2. Target Production Architecture (Phases 1–14)

```mermaid
flowchart TD
    GHWeb["GitHub Webhook / Issue / UI"] --> GW["Authenticated FastAPI Gateway (/api/v1)"]
    GW --> RBAC["OAuth/OIDC + RBAC + Rate Limiter"]
    GW --> PG[("PostgreSQL + pgvector + Alembic")]
    GW --> Queue["Durable Redis Queue (ARQ / Dramatiq)"]
    Queue --> Worker["Worker Processes (Leases + Heartbeats + DLQ)"]
    Worker --> Orch["JobOrchestrator + JobStateMachine"]
    Orch --> Intel["Hybrid RAG (AST + BM25 + Embeddings + Dep Graph)"]
    Orch --> LLMGW["Multi-Provider LLM Gateway (OpenAI / Anthropic / Gemini / Ollama)"]
    Orch --> Sandbox["Docker Sandbox (--network none, --read-only, non-root, seccomp)"]
    Orch --> GitOps["GitWorkspaceService + GitAskpassSession"]
    Orch --> OTel["OpenTelemetry -> Prometheus / Grafana / Logs"]
    UI["Next.js Dashboard (SSE Live Updates)"] --> GW
```
