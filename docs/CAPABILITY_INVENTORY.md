# Complete Current Capability Inventory

**Audit Date:** 2026-12-08  
**Checkpoint:** `main` @ `602825e` (**588 passed**, 0 failed, **1 skipped** live infra test; Ruff & strict Mypy clean across 44 source files).

---

## A. Backend Engineering

| Capability | Status | File & Key Symbols | Tests | Known Limitations / Next Action |
| :--- | :--- | :--- | :--- | :--- |
| FastAPI App & Lifespan | **COMPLETE** | `app/main.py` (`create_app`, `lifespan`) | `tests/unit/test_main.py` | None; keep as-is. |
| API Versioning & Errors | **COMPLETE** | `app/main.py`, `app/api/jobs.py` (`/api/v1`, `X-Correlation-ID`, `413` guard, JSON handlers) | `tests/unit/test_main.py`, `test_jobs_api.py` | None; keep as-is. |
| Config & Validation | **COMPLETE** | `app/core/config.py` (`Settings`, `get_settings`), `app/api/schemas.py` | `tests/unit/test_config.py`, `test_schemas.py` | None; keep as-is. |
| Dual DB (SQLite & PostgreSQL) | **IMPLEMENTED, VERIFICATION PENDING** | `app/db/session.py` (`_build_engine`, `AsyncSessionLocal`), `app/db/models.py` | `tests/unit/test_session.py`, `test_models.py` | SQLite verified; live PostgreSQL `asyncpg` blocked locally (CI job exists). |
| Alembic Migrations | **IMPLEMENTED, VERIFICATION PENDING** | `alembic/versions/0001..0003` | `test_session.py`, `test_distributed_orchestration.py` | Verified on SQLite; live PostgreSQL verification pending CI run. |
| Optimistic Concurrency & Idempotency | **COMPLETE** | `app/orchestrator/state_machine.py` (`atomic_transition`), `app/services/idempotency.py` (`IdempotencyService`) | `test_workflow_authorization.py`, `test_jobs_api.py` | None; keep as-is. |
| Health Probes & Graceful Shutdown | **COMPLETE** | `app/api/health.py` (`/health/live`, `/health/ready`), `app/orchestrator/workflow.py` (`shutdown`) | `test_main.py`, `test_distributed_orchestration.py` | Redis readiness verified via mocks; live Redis ping pending CI. |

## B. Distributed Systems

| Capability | Status | File & Key Symbols | Tests | Known Limitations / Next Action |
| :--- | :--- | :--- | :--- | :--- |
| State Machine & Orchestrator | **COMPLETE** | `app/orchestrator/state_machine.py` (`JobStateMachine`), `workflow.py` (`JobOrchestrator`) | `test_orchestrator.py`, `test_end_to_end_workflow.py` | Keep as-is. |
| Transactional Outbox & Redis Streams | **IMPLEMENTED, VERIFICATION PENDING** | `app/orchestrator/dispatch.py` (`TaskDispatcher`, `TaskRepository`), `queue.py` (`RedisTaskQueue`, `InMemoryTaskQueue`) | `test_distributed_orchestration.py` | `InMemoryTaskQueue` verified; live `RedisTaskQueue` Streams pending CI. |
| Standalone Worker, Leases & Fencing | **COMPLETE** (Offline) | `app/orchestrator/worker.py` (`WorkerExecutor`), `leases.py` (`LeaseManager`, `FencingError`) | `test_distributed_orchestration.py` | Multi-worker behavior verified on SQLite + in-memory queue. |
| Retry, DLQ, Replay & Cancellation | **COMPLETE** | `app/orchestrator/retry.py` (`RetryPolicy`, `classify_failure`), `dispatch.py` (`CancellationManager`, `replay_dead_letter`) | `test_distributed_orchestration.py` | Keep as-is. |
| Durable Crash Recovery & Workspace Reconstruction | **COMPLETE** | `app/orchestrator/workflow.py` (`recover_interrupted_jobs_durable`, `ensure_workspace_ready`) | `test_distributed_orchestration.py` | Keep as-is. |

## C. Codebase Intelligence

| Capability | Status | File & Key Symbols | Tests | Known Limitations / Next Action |
| :--- | :--- | :--- | :--- | :--- |
| Repo Discovery & Cloning | **COMPLETE** | `app/intelligence/workspace.py` (`WorkspaceManager`), `app/services/git_service.py` (`clone_repository`) | `test_intelligence.py`, `test_git_and_pr.py` | Python-centric workspace hints; keep and extend. |
| AST Parsing & Structural Chunking | **PARTIAL** | `app/intelligence/parser.py` (`PythonASTParser`), `chunker.py` (`CodeChunker`) | `test_intelligence.py` | Python AST only; non-Python falls back to 150-line sliding windows. |
| Indexing & Lexical/Symbol Retrieval | **PARTIAL** | `app/intelligence/indexer.py` (`CodebaseIndexer`), `retriever.py` (`CodebaseRetriever`) | `test_intelligence.py` | Regex token overlap + symbol/path heuristics only; no BM25 IDF, no embeddings/vector search, no dependency graph, no incremental hash caching. |
| Context Builder & Token Budgeting | **PARTIAL** | `app/intelligence/context_builder.py` (`ContextBuilder`, `DEFAULT_MAX_CONTEXT_CHARS=24000`) | `test_intelligence.py` | Character-based budget only (not tokenizer-aware); no explicit source provenance API. |
| Retrieval Evaluation | **MISSING** | — | — | No retrieval precision/recall benchmark suite. |

## D. Agentic AI Capabilities

| Capability | Status | File & Key Symbols | Tests | Known Limitations / Next Action |
| :--- | :--- | :--- | :--- | :--- |
| Issue Analysis, Planning & Structured Output | **COMPLETE** | `app/services/issue_ingestion.py`, `app/intelligence/planner.py` (`PlanningEngine`, `ImplementationPlan`) | `test_issue_ingestion.py`, `test_llm_and_planner.py` | Single-shot planner (no hierarchical task decomposition graph). |
| Code Generation, Multi-File Patching & Diffs | **COMPLETE** | `app/intelligence/coder.py` (`CodeGenerator`, `FileChange`, `CodeGenerationResult`) | `test_coder.py`, `test_end_to_end_workflow.py` | Generates full-file content for `create`/`modify` (can be token-heavy on large files). |
| Test Execution & Bounded Repair Loop | **COMPLETE** | `app/execution/repair.py` (`RepairEngine`, `run_tests_and_repair_loop`) | `test_execution.py`, `test_end_to_end_workflow.py` | Fixed 3,000-char tail failure summary; lacks repeated-failure loop detector or critic agent. |
| Human-in-the-Loop & Scope Enforcement | **COMPLETE** | `app/services/approval.py`, `workflow_auth.py` (`WorkflowAuthorizationPolicy`), `coder.py` | `test_approval_service.py`, `test_workflow_authorization.py` | Strong; keep as-is. |
| Reflection, Critic Agent, Memory & Token Budgets | **MISSING** | — | — | No critic/reviewer agent, no cross-step memory, no per-job LLM token/cost cap. |

## E. LLM Infrastructure

| Capability | Status | File & Key Symbols | Tests | Known Limitations / Next Action |
| :--- | :--- | :--- | :--- | :--- |
| Provider Abstraction, OpenAI & Mock | **COMPLETE** | `app/adapters/llm.py` (`BaseLLMClient`, `OpenAILLMClient`, `MockLLMClient`, `get_llm_client`) | `test_llm_and_planner.py` | Supports OpenAI-compatible `base_url` (e.g. Ollama/vLLM), but no native Anthropic/Gemini adapters. |
| Retries, Fallbacks, Circuit Breaker, Token/Cost Tracking, Caching | **MISSING** | — | — | Only `WorkerExecutor` retries whole stages; `OpenAILLMClient` has no 429/backoff, fallback routing, or token/cost telemetry. |

## F. Security

| Capability | Status | File & Key Symbols | Tests | Known Limitations / Next Action |
| :--- | :--- | :--- | :--- | :--- |
| Docker Sandbox (`--network none`, `--read-only`, `--cap-drop ALL`, non-root) | **IMPLEMENTED, VERIFICATION PENDING** | `app/execution/runner.py` (`DockerExecutionBackend`, `SandboxRunner`) | `test_execution.py` (mocked subprocess) | Docker CLI calls are mocked; real container execution unverified locally. |
| Cross-Platform `SecureProcessRunner` & `GitAskpassSession` | **COMPLETE** | `app/services/git_service.py`, `app/services/git_credentials.py` | `test_git_and_pr.py`, `test_git_credentials.py` | Windows TCP loopback fallback documented in `THREAT_MODEL.md`. |
| Path Traversal, Command Allowlist, URL/SSRF Guards | **COMPLETE** | `workspace.py` (`resolve_safe_path`), `runner.py` (`ALLOWED_COMMAND_BINARIES`), `git_service.py` | `test_execution.py`, `test_git_and_pr.py` | Symlink escape & `.gitmodules` submodule checks still partial. |
| Approval Integrity & Secret Redaction | **COMPLETE** | `workflow_auth.py` (SHA bindings), `git_credentials.py` (`redact_secrets`) | `test_workflow_authorization.py`, `test_git_credentials.py` | Keep as-is. |
| SAST/Secret Scan, Audit Log Table | **MISSING** | — | — | No automated patch secret scanner or persistent security audit table. |

## G. Authentication & Authorization

| Capability | Status | File & Key Symbols | Tests | Known Limitations / Next Action |
| :--- | :--- | :--- | :--- | :--- |
| API Key Auth (Constant-Time) & Workflow/Worker Auth | **COMPLETE** | `app/core/auth.py` (`get_current_api_key`, `verify_api_key`), `workflow_auth.py`, `worker.py` | `test_auth.py`, `test_workflow_authorization.py` | Single shared `API_KEY` only. |
| OAuth/JWT, Users, RBAC, Repo Permissions, Tenant Isolation | **MISSING** | — | — | Planned for Phase 7. |

## H. GitHub Integration

| Capability | Status | File & Key Symbols | Tests | Known Limitations / Next Action |
| :--- | :--- | :--- | :--- | :--- |
| Issue Ingestion, Clone, Branch, Commit, Push, PR Creation & Duplicate Prevention | **COMPLETE** (Mocked/Local Git) | `app/adapters/github.py`, `issue_ingestion.py`, `git_service.py`, `pr_service.py` | `test_github_adapter.py`, `test_git_and_pr.py`, `test_issue_ingestion.py` | Real local Git tested; live GitHub API mocked. |
| GitHub App, Signed Webhooks, Check Runs, Issue/PR Comments | **MISSING** | — | — | Planned for Phase 8. |

## I. Observability

| Capability | Status | File & Key Symbols | Tests | Known Limitations / Next Action |
| :--- | :--- | :--- | :--- | :--- |
| Correlation IDs, Job History, Heartbeats & Queue Metrics | **PARTIAL** | `app/main.py` (`X-Correlation-ID`), `jobs.py` (`/metrics/orchestration`), `models.py` (`WorkerHeartbeat`) | `test_main.py`, `test_distributed_orchestration.py` | No structured JSON log formatter, no Prometheus `/metrics`, no OpenTelemetry tracing, no LLM cost telemetry. |

## J–L. Evaluation, Frontend & Infrastructure

| Area | Status | Evidence | Remaining Gaps |
| :--- | :--- | :--- | :--- |
| **J. Evaluation & Benchmarking** | **PARTIAL** | **588 offline tests** (`tests/unit/*`, `tests/integration/test_end_to_end_workflow.py`) | No SWE-bench / real-issue benchmark harness or retrieval quality benchmark. |
| **K. Frontend & UX** | **MISSING** | — | No Next.js/React/HTML UI; API-only (`OpenAPI /docs`). |
| **L. Deployment & Infrastructure** | **IMPLEMENTED, VERIFICATION PENDING** | `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`, `.env.example`, `docs/*` | No cloud IaC (Terraform/Helm), no secret manager integration; Docker/CI unverified locally. |
