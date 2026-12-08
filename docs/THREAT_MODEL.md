# Threat Model (Phase 0)

**Last Updated:** 2026-12-08  
**System:** Agentic Software Development Workflow

---

## 1. Trust Boundaries

1. **External Untrusted Inputs:** GitHub issue titles/bodies/comments, target repository source files, dependency manifests, test suites, webhook payloads, and raw LLM completions.
2. **API Perimeter:** FastAPI HTTP endpoints (`/jobs/*`, `/health`, future `/webhooks/github`).
3. **Orchestrator & Persistence Boundary:** `JobOrchestrator`, `JobStateMachine`, `WorkflowAuthorizationPolicy`, and SQLite/PostgreSQL.
4. **Execution Sandbox Boundary:** `DockerExecutionBackend` containers (or `LocalSubprocessBackend` when explicitly enabled) running untrusted repository code and tests.
5. **Credential & Git Boundary:** `GITHUB_TOKEN`, `LLM_API_KEY`, `API_KEY`, and `GitAskpassSession` IPC channel.

---

## 2. Threat Matrix

| ID | Threat | Attack Vector | Current Mitigations | Residual Risk / Gap |
| :--- | :--- | :--- | :--- | :--- |
| **T-01** | **Prompt Injection via Issue or Repo** | Malicious instructions in GitHub issue body, comments, or repo code attempting to exfiltrate secrets or modify `.git`/outside files. | `SYSTEM_PLANNING_PROMPT` / `SYSTEM_CODER_PROMPT` warn against untrusted input; `CodeGenerator` blocks `.git` and `..`; mandatory `AWAITING_APPROVAL` and `OPENING_PR` human gates. | LLM could still propose subtle backdoors in allowed files; requires Phase 4/6 static/security review gate and diff-size/policy checks. |
| **T-02** | **Sandbox Escape / Host Compromise** | Malicious `pytest` or repo code executing host binaries, reading host files, or exfiltrating data over network. | `DockerExecutionBackend`: `--network none`, `--read-only`, `--tmpfs /tmp:rw,noexec,nosuid,size=64m`, `--cap-drop ALL`, `--security-opt=no-new-privileges`, `--user 1000:1000`, memory/CPU/PID limits, command binary allowlist, env secret scrubbing. | No custom seccomp profile yet; no real Docker integration test in CI; `LocalSubprocessBackend` lacks `SecureProcessRunner` containment. |
| **T-03** | **Credential / Token Leakage** | Tokens leaked via git CLI args, `.git/config`, logs, exception tracebacks, or subprocess env. | `SecretStr` in `Settings` & `GitCredential`; `GitAskpassSession` keeps tokens out of helper scripts/CLI args; `prepare_safe_environment` strips `SENSITIVE_ENV_VARS`; `BoundedStreamDrainer` redacts `ghp_`/`sk-`/`Bearer` patterns. | On Windows (`AF_UNIX` unavailable), `GitAskpassSession` uses loopback TCP with `_AGY_ASKPASS_NONCE` in child env (readable by same-user processes). |
| **T-04** | **Workflow & Approval Bypass** | External caller calling `PATCH /status` to jump to `OPENING_PR`, or triggering codegen/PR without tests passing. | `WorkflowAuthorizationPolicy` blocks `PROTECTED_INTERNAL_STATES` via external `PATCH`, enforces `plan.status == "approved"`, binds plan approval to `plan.approved_plan_hash` and `approved_base_commit_sha`, binds PR authorization to `job.approved_diff_hash` and passing `test_output` (`exit_code == 0`), prevents concurrent races via `Job.version` optimistic locking, and fences stale workers via `TaskLease` monotonic `fencing_token` + server-side worker re-validation. | No per-user RBAC or audit log table yet (Phase 7). |
| **T-05** | **Path Traversal & Malicious Git Hooks** | Path `../../etc/passwd` in `FileChange`, symlinks in repo, or `.git/hooks/post-checkout` RCE. | `WorkspaceManager.resolve_safe_path` checks `relative_to(workspace)`; `GitWorkspaceService` sets `core.hooksPath` to an empty temp dir. | Symlink targets inside workspace and malicious `.gitmodules`/submodules are not yet explicitly blocked during `clone`/patch validation. |
| **T-06** | **Denial of Service / Resource Exhaustion** | Fork bombs, huge git output, infinite repair loops, or concurrent job flooding. | Docker `--pids-limit 100`, `--memory 512m`; `BoundedStreamDrainer` (64 KiB cap); `WindowsJobRunner` / `POSIXProcessRunner` timeouts; `max_retries` bound; `uq_active_job_per_issue` partial unique index. | No API rate limiting, no per-job LLM token/cost budget, no repo size limit before clone, and no workspace disk cleanup. |
| **T-07** | **Unauthenticated / Over-privileged Access** | Calling API endpoints when `API_AUTH_ENABLED=False` or sharing one static `API_KEY`. | Production validator requires `api_auth_enabled=True` and `len(api_key) >= 16`; constant-time comparison (`secrets.compare_digest`). | No OAuth/OIDC, no RBAC roles, no job ownership isolation, and no webhook HMAC signature verification yet. |
