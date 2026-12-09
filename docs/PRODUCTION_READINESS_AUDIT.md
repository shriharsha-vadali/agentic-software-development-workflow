# Production Readiness Audit (Phase 0)

**Project:** Agentic Software Development Workflow  
**Audit Date:** 2026-12-08  
**Baseline Commit:** `3f15c67` (`fix: manage orchestrator and GitHub client lifecycle at app scope`)  
**Scope:** Full read-only inspection of `app/`, `tests/`, `pyproject.toml`, and `.env.example`.

---

## 1. Baseline Quality Gate Results

| Check | Command | Result |
| :--- | :--- | :--- |
| **Test Suite** | `python -m pytest tests/ -v` | **563 passed**, 0 failed, 0 skipped, 2 deprecation warnings (`62.19s`) |
| **Ruff Lint** | `python -m ruff check app/ tests/` | **All checks passed** |
| **Ruff Format** | `python -m ruff format --check app/ tests/` | **62 files already formatted** |
| **Mypy (`strict = true`)** | `python -m mypy app/` | **Success: no issues found in 38 source files** |

> [!NOTE]
> `README.md` currently states `293 automated tests`, which is outdated; the actual suite has **563 tests** across 18 unit test files and 1 integration test file (`tests/integration/test_end_to_end_workflow.py`).

---

## 2. Executive Summary

The codebase has a strong foundational core: strict Pydantic v2 validation, a well-guarded SQLAlchemy 2.x state machine (`JobStateMachine`), centralized authorization policies (`WorkflowAuthorizationPolicy`), hardened Docker execution arguments (`DockerExecutionBackend`), and newly implemented Stage 1 (`GitAskpassSession`) and Stage 2 (`SecureProcessRunner`) security primitives.

However, the platform is **not yet production-ready**. Several critical end-to-end links are disconnected or single-node only:
- Target repositories are **never cloned** into job workspaces, and feature branches are **never pushed** before PR creation.
- Production database support (`asyncpg` / PostgreSQL), Alembic migrations, and distributed durable job queues are absent (SQLite-only + in-process `asyncio.Task`s).
- `OpenAILLMClient` ignores `LLM_API_BASE_URL` in `get_llm_client()`.
- Multi-user RBAC, GitHub App webhooks, OpenTelemetry observability, and real-world benchmarking do not exist yet.

---

## 3. Audit Findings by Severity

### Resolution Status After Phase 2

- **Resolved (Phase 1):** `C-01` (Git clone & push wired with `GitAskpassSession`), `C-03` (PostgreSQL `asyncpg` + Alembic migrations), `H-01` (`get_llm_client` passes `base_url`), `H-02` (`run_execution_phase` uses `ContextBuilder` retrieval context), `H-03` (`recover_interrupted_jobs` captures original status before setting `FAILED`), `H-04` (`Job.version` optimistic locking + `atomic_transition`), `M-02` (`/health/live` and `/health/ready`), `M-03` (`/api/v1` + `X-Correlation-ID` + unified error handlers), `M-05` (plan hash, base commit SHA, and diff hash bindings), `L-03` (Starlette `422` deprecation warnings removed).
- **Resolved (Phase 2):** `C-02` (durable transactional outbox `TaskDispatch`, `RedisTaskQueue` Streams + `InMemoryTaskQueue`, separate `WorkerExecutor` process, `LeaseManager` monotonic fencing tokens, `CancellationManager` cross-worker cancellation, `DeadLetterTask` + replay, and `/health/ready` Redis ping check). Live PostgreSQL 16 Alembic migrations and `RedisTaskQueue` integration passed in CI run `48055008130`; Linux `mypy` defect in `app/services/git_service.py` fixed in M1. Live Docker daemon testing remains pending local Docker availability.
- **Partially Resolved:** `M-01` (`GitWorkspaceService.cleanup()` added; automatic workspace cleanup on terminal jobs deferred to Phase 6).
- **Remaining (Phases 3–14):** `C-04` (static `API_KEY` → Phase 7 OAuth/RBAC), `H-05` (real Docker execution tests → Phase 6), `H-06` (multi-provider LLM gateway → Phase 5), `M-04` (semantic/BM25 RAG → Phase 3), `M-06` (frontend & full release CD → Phase 12).

### Critical Findings

1. **C-01: Missing Git Clone & Push in Live Orchestration (`app/orchestrator/workflow.py`, `app/services/git_service.py`)**
   - `JobOrchestrator.run_planning_phase` calls `WorkspaceManager.create_workspace(job.id)`, creating an **empty** directory and running `CodebaseIndexer.index_workspace(ws_path)` against zero files.
   - `JobOrchestrator.complete_pull_request` calls `GitWorkspaceService.create_feature_branch` (which runs `git init` if `.git` is missing) and `stage_and_commit`, then immediately calls `PullRequestService.create_pull_request_for_job` without pushing the branch to `origin`.
   - `GitWorkspaceService` has no `clone_repository` or `push_branch` methods, and `GitAskpassSession` (`app/services/git_credentials.py`) is not yet wired into `GitWorkspaceService`.
   - **Impact:** End-to-end execution works only in mocked tests; live GitHub PR creation fails because the remote branch does not exist and planning has no repository code.

2. **C-02: In-Process Background Tasks Only — No Durable Queue (`app/orchestrator/workflow.py`)**
   - `start_background_planning` and `start_background_execution` spawn in-process `asyncio.create_task` coroutines tracked in `self._active_tasks`.
   - Multi-worker Uvicorn/Gunicorn deployments cannot share `_active_tasks`, causing `POST /jobs/{id}/cancel` to miss tasks on other workers, and process crashes kill all in-flight jobs.

3. **C-03: SQLite-Only Persistence & No Schema Migrations (`app/core/config.py`, `app/db/session.py`)**
   - `Settings.validate_sqlite_only` explicitly rejects non-SQLite URLs (`postgresql+asyncpg://`).
   - Schema creation relies solely on `Base.metadata.create_all()` in `init_db()` with no Alembic migration history.

4. **C-04: Single Shared Static API Key / No User Identity or RBAC (`app/core/auth.py`)**
   - `get_current_api_key` validates a single shared `API_KEY` secret (and defaults `api_auth_enabled=False` in non-production environments).
   - There is no user identity, OAuth/OIDC, GitHub App installation auth, repository-level authorization, job ownership, or role separation (`Administrator`, `Developer`, `Reviewer`, `Observer`).

---

### High Findings

5. **H-01: `get_llm_client()` Ignores `settings.llm_api_base_url` (`app/adapters/llm.py:262-273`)**
   - `get_llm_client()` constructs `OpenAILLMClient(api_key=..., model=..., timeout=60.0)` without passing `base_url=settings.llm_api_base_url`. Custom OpenAI-compatible endpoints (Ollama, Azure/LiteLLM proxies) are silently ignored.

6. **H-02: `run_execution_phase` Drops Retrieved Codebase Context (`app/orchestrator/workflow.py:254, 277`)**
   - `CodeGenerator.generate_code` receives `codebase_context=f"Issue: #{job.issue_number} - {issue_data.title}"` instead of the `CodebaseRetriever` + `ContextBuilder` output computed during planning.

7. **H-03: `recover_interrupted_jobs()` Overwrites Status Before Logging Diagnostic (`app/orchestrator/workflow.py:416-420`)**
   - `job.status = JobStatus.FAILED` is assigned *before* formatting `f"Job interrupted in '{job.status.value}'..."`, so `error_message` always records `'FAILED'` instead of the actual interrupted state.

8. **H-04: Missing Concurrency Locking on State Transitions & Duplicate Operations (`app/api/jobs.py`, `app/orchestrator/workflow.py`)**
   - No optimistic locking (`version` column) or row-level `SELECT ... FOR UPDATE` guards concurrent `approve`, `execute`, `cancel`, or `approve-pr` calls.

9. **H-05: No Real Container Execution Tests & `LocalSubprocessBackend` Bypass (`app/execution/runner.py`)**
   - All Docker tests in `tests/unit/test_execution.py` mock `asyncio.create_subprocess_exec` and `is_docker_available`. `LocalSubprocessBackend` uses raw `asyncio.create_subprocess_exec` rather than `SecureProcessRunner`.

10. **H-06: No Token/Cost Budgets, Circuit Breakers, or Multi-Provider Support (`app/adapters/llm.py`)**
    - Only `OpenAILLMClient` and `MockLLMClient` exist. No Anthropic/Gemini adapters, no rate-limit/429 backoff, no circuit breaker, no token/cost accounting, and no per-job LLM budget cap.

---

### Medium Findings

11. **M-01: `GitWorkspaceService` Leaks `empty_hooks_dir` Temp Directories (`app/services/git_service.py:1299-1305`)**
    - `tempfile.mkdtemp(prefix="agentic_empty_hooks_")` is created per instance and never removed; `WorkspaceManager.cleanup_workspace` is never invoked for terminal jobs.

12. **M-02: Readiness Probe Does Not Check Dependencies (`app/api/health.py`)**
    - `/health` always returns `{"status": "healthy"}` without checking DB connectivity, queue/worker health, or Docker availability.

13. **M-03: Structured Error Envelope Not Uniformly Enforced (`app/api/jobs.py`, `app/main.py`)**
    - Endpoints raise `HTTPException(detail=str(...))` ad-hoc without a global exception handler, correlation IDs, or API version prefix (`/api/v1`).

14. **M-04: Lexical-Only Retrieval (`app/intelligence/retriever.py`)**
    - `CodebaseRetriever` uses regex token overlap + heuristic bonuses; no BM25/TF-IDF weighting, no semantic embeddings, no call/import dependency graph, and no incremental content-hash caching.

15. **M-05: Plan & PR Approval Not Cryptographically Bound to Content Hash (`app/db/models.py`, `app/services/approval.py`)**
    - Approval checks `job.plan.status == "approved"` and latest `test_output` exit code, but does not bind approval to an immutable plan hash, base commit SHA, or reviewed diff SHA.

16. **M-06: No Deployment Artifacts, CI/CD, Observability, or Frontend (`Dockerfile`, `docker-compose.yml`, `.github/workflows/`)**
    - No `Dockerfile`, `docker-compose.yml`, GitHub Actions workflows, OpenTelemetry/Prometheus instrumentation, or Next.js dashboard exist yet.

---

### Low Findings

17. **L-01: Legacy/Unused Scaffolding & Untracked Root Artifacts**
    - `app/agent/__init__.py` (legacy reference to `orchestrator.py`), `prompts/.gitkeep` (empty), and untracked `.pytest-collection.txt` / `stage2_corrected.diff` in repository root.

18. **L-02: Outdated `README.md` & `.env.example` Drift**
    - `README.md` cites `293 automated tests`; `.env.example` omits `API_AUTH_ENABLED` / `API_KEY` and references `app/config.py` (actual path is `app/core/config.py`).

19. **L-03: Starlette Deprecation Warnings**
    - `app/api/jobs.py` uses `HTTP_422_UNPROCESSABLE_ENTITY` (4 occurrences) alongside `HTTP_422_UNPROCESSABLE_CONTENT`, triggering Starlette deprecation warnings.
