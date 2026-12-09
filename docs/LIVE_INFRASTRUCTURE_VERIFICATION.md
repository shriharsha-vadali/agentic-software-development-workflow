# Live Infrastructure Verification Report (M1)

**Verification Date:** 2026-12-09  
**Target Commit:** `602825e` (+ local uncommitted Linux Mypy fix in `app/services/git_service.py`)  
**CI Run Inspected:** GitHub Actions Run [`48055008130`](https://github.com/shriharsha-vadali/agentic-software-development-workflow/actions/runs/48055008130)

---

## 1. GitHub Actions CI Evidence (`run 48055008130` on `602825e`)

| CI Job | Step | Result | Details |
| :--- | :--- | :--- | :--- |
| **`integration-postgres-redis`** (`147438169352`) | `Initialize containers` (`postgres:16-alpine`, `redis:7-alpine`) | **SUCCESS** | Health checks passed |
| **`integration-postgres-redis`** | `Run Alembic migrations against PostgreSQL` (`upgrade head`, `downgrade base`, `upgrade head`) | **SUCCESS** | Full PostgreSQL 16 schema lifecycle verified |
| **`integration-postgres-redis`** | `Run PostgreSQL & Redis integration tests` (`pytest tests/unit/test_distributed_orchestration.py -v`) | **SUCCESS** | Real `asyncpg` + `RedisTaskQueue` Streams test executed and passed |
| **`unit-and-quality`** (`147438168782`) | `ruff check` & `ruff format --check` | **SUCCESS** | Clean |
| **`unit-and-quality`** | `python -m mypy app/` | **FAILURE** | **93 `name-defined` errors on Linux** in `app/services/git_service.py` because `WindowsJobRunner` was outside `if sys.platform == "win32":` |
| **`unit-and-quality`** | `python -m pytest tests/ -v` | **SKIPPED** | Skipped due to prior `mypy` failure |

---

## 2. Defects Discovered & Corrected (M1H)

1. **Linux Mypy Failure (`app/services/git_service.py`):**
   - Defined `_is_valid_handle` and `WindowsJobRunner` unconditionally outside `if sys.platform == "win32":`, causing strict `mypy` on Ubuntu Linux to fail with 93 `Name "kernel32" / "ctypes" / "wintypes" is not defined` errors in CI (`unit-and-quality`).
   - **Correction:** Scoped `_is_valid_handle` and `WindowsJobRunner` under `if sys.platform == "win32":` with an `else:` stub `WindowsJobRunner` raising `ProcessRunnerError`. Both `mypy app/` (Windows) and `mypy --platform linux app/` (Linux) now report **Success: no issues found in 44 source files**.
2. **Redis PEL Abandonment & Unbounded Stream Growth (`app/orchestrator/queue.py`, `app/orchestrator/worker.py`):**
   - Workers crashing *after* `XREADGROUP` delivery and *before* SQL `LeaseManager.acquire_lease` (or *before* `XACK`) left entries stranded in the Redis Pending Entries List (PEL), and `XADD` lacked `maxlen` trimming.
   - **Correction:** Added `max_stream_len=10_000` (`approximate=True`) to `RedisTaskQueue.publish`, implemented `RedisTaskQueue.reclaim_pending` using Redis `XAUTOCLAIM`, and wired `WorkerExecutor.run_maintenance_cycle` to reclaim and process/ack idle PEL entries.

---

## 3. Verification Scope Distinction (Local vs. CI)

| Area | Verification Scope | Evidence & Notes |
| :--- | :--- | :--- |
| **Offline Suite** | **Local + CI** | `589 passed, 0 failed, 2 skipped` (`65.29s`), `ruff check` & `ruff format --check` (`69` files) clean, `git diff --check` clean. |
| **Linux-Targeted Mypy Simulation** | **Local (`--platform linux`)** | `python -m mypy --platform linux app/` passed (`44` files); awaiting post-push Ubuntu CI run confirmation. |
| **Live PostgreSQL (`asyncpg` + Alembic `0001–0003`)** | **Live CI (`postgres:16-alpine`)** | `integration-postgres-redis` passed `upgrade head -> downgrade base -> upgrade head` and `test_live_postgres_and_redis_integration_when_configured` in run `48055008130` (local `psql` not installed). |
| **Live Redis Streams (`RedisTaskQueue`)** | **Live CI (`redis:7-alpine`)** | `publish`/`consume`/`ack`/`ping` verified in run `48055008130`; `XAUTOCLAIM` + `maxlen` added and ready for post-push CI run. |
| **Mocked Docker Sandbox** | **Local Offline** | `tests/unit/test_execution.py` verifies CLI flags (`--network none`, `--read-only`, `--cap-drop ALL`, `--user 1000:1000`, limits) via mocks. |
| **Live Docker & Compose Stack** | **CI Pending Post-Push (`ubuntu-latest`)** | Added `integration-docker` job to `.github/workflows/ci.yml` (`docker compose config`, `docker build`, `docker compose up -d postgres redis api worker`, `/health/ready`, and `test_live_docker_sandbox_isolation_when_enabled`). Local `docker` CLI not installed. |

---

## 4. Remaining Risks & Reproduction Commands

1. **Docker Daemon Unavailable Locally:** Install Docker Desktop (Windows/macOS) or Docker Engine (Linux) and run:
   ```bash
   docker compose up --build -d
   docker compose ps
   docker pull python:3.11-slim
   ```
2. **Expanded Multi-Worker Redis/Postgres Stress Tests:** Once Docker is available (or in CI), run:
   ```bash
   docker compose up -d postgres redis
   INTEGRATION_DATABASE_URL="postgresql+asyncpg://agentic:agentic_dev_pass@localhost:5432/agentic_workflow" \
   INTEGRATION_REDIS_URL="redis://localhost:6379/0" \
   python -m pytest tests/unit/test_distributed_orchestration.py -v
   ```
3. **Redis Streams PEL Recovery Note:** Worker lease reclamation currently relies on authoritative SQL `LeaseManager.reclaim_expired_leases` re-enqueuing a fresh `TaskDispatch` message rather than Redis `XAUTOCLAIM`; abandoned Redis PEL entries remain benignly unacked unless `XAUTOCLAIM` cleanup is added later.
