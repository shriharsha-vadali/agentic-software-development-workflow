"""
app/orchestrator/workflow.py
----------------------------
Core persistent workflow orchestrator.
Coordinates the end-to-end autonomous engineering pipeline across all states,
enforcing human approval checkpoints, test execution, bounded repair loops,
and background execution recovery.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.adapters.github import GitHubClient
from app.adapters.llm import BaseLLMClient, get_llm_client
from app.db.models import Artifact, Job, JobStatus
from app.execution.repair import RepairEngine
from app.execution.runner import SandboxRunner
from app.intelligence.coder import CodeGenerator
from app.intelligence.context_builder import ContextBuilder
from app.intelligence.indexer import CodebaseIndexer
from app.intelligence.planner import (
    ImplementationPlan,
    ImplementationStep,
    PlanningEngine,
)
from app.intelligence.retriever import CodebaseRetriever
from app.intelligence.workspace import WorkspaceManager
from app.orchestrator.queue import TaskQueueBackend
from app.orchestrator.state_machine import JobStateMachine
from app.services.approval import PlanApprovalService
from app.services.git_credentials import GitCredentialProvider, SettingsPATCredentialProvider
from app.services.git_service import GitWorkspaceService
from app.services.issue_ingestion import NormalizedIssueData
from app.services.pr_service import PullRequestService
from app.services.workflow_auth import WorkflowAuthorizationPolicy, compute_diff_hash

logger = logging.getLogger(__name__)


class JobOrchestrator:
    """Coordinates persistent execution of the autonomous engineering pipeline."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        github_client: GitHubClient,
        llm_client: BaseLLMClient | None = None,
        workspace_manager: WorkspaceManager | None = None,
        runner: SandboxRunner | None = None,
        git_service: GitWorkspaceService | None = None,
        credential_provider: GitCredentialProvider | None = None,
        task_queue: TaskQueueBackend | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.github_client = github_client
        self.llm_client = llm_client or get_llm_client()
        self.workspace_manager = workspace_manager or WorkspaceManager()
        self.runner = runner or SandboxRunner()

        # Component services
        self.indexer = CodebaseIndexer(self.workspace_manager)
        self.context_builder = ContextBuilder()
        self.planning_engine = PlanningEngine(self.llm_client)
        self.code_generator = CodeGenerator(self.llm_client, self.workspace_manager)
        self.repair_engine = RepairEngine(self.runner, self.code_generator)
        self.git_service = git_service or GitWorkspaceService(self.runner)
        self._credential_provider = credential_provider
        self.pr_service = PullRequestService(self.github_client)
        self.task_queue = task_queue

        # Track active background tasks: job_id -> Task
        self._active_tasks: dict[int, asyncio.Task[Any]] = {}

    def _get_credential_provider(self) -> GitCredentialProvider:
        """Return configured GitCredentialProvider (lazily instantiated from Settings)."""
        if self._credential_provider is None:
            self._credential_provider = SettingsPATCredentialProvider()
        return self._credential_provider

    def _resolve_canonical_git_host(self) -> str:
        """Resolve canonical Git host from GitHubClient.base_url."""
        parsed = urlsplit(self.github_client.base_url)
        host = (parsed.hostname or "").lower()
        if host in ("api.github.com", "github.com", ""):
            return "github.com"
        return host

    def _resolve_clone_url(self, canonical_host: str, job: Job) -> str:
        """Construct the canonical HTTPS clone URL for a Job."""
        return f"https://{canonical_host}/{job.repo_owner}/{job.repo_name}.git"

    async def _get_job(self, db: AsyncSession, job_id: int) -> Job:
        """Fetch Job eagerly loading relationships with fresh DB state."""
        stmt = (
            select(Job)
            .options(selectinload(Job.plan), selectinload(Job.artifacts))
            .where(Job.id == job_id)
            .execution_options(populate_existing=True)
        )
        result = await db.execute(stmt)
        job = result.scalars().first()
        if job is None:
            raise ValueError(f"Job {job_id} not found in database.")
        return job

    async def _get_or_create_issue_data(self, db: AsyncSession, job: Job) -> NormalizedIssueData:
        """Retrieve existing issue_data artifact or fetch from GitHub and attach to job."""
        for art in job.artifacts:
            if art.artifact_type == "issue_data":
                return NormalizedIssueData.model_validate_json(art.content)

        # Fetch from GitHub directly and attach artifact to the existing Job
        repo_data = await self.github_client.get_repository(job.repo_owner, job.repo_name)
        issue = await self.github_client.get_issue(job.repo_owner, job.repo_name, job.issue_number)
        comments = await self.github_client.get_all_issue_comments(
            job.repo_owner, job.repo_name, job.issue_number
        )

        normalized = NormalizedIssueData(
            owner=job.repo_owner,
            repo=job.repo_name,
            issue_number=job.issue_number,
            issue_url=issue.html_url
            or f"https://github.com/{job.repo_owner}/{job.repo_name}/issues/{job.issue_number}",
            title=issue.title,
            body=issue.body or "",
            state=issue.state,
            author=issue.user.login,
            labels=[lbl.name for lbl in issue.labels],
            comments_count=len(comments),
            comments=[
                {
                    "id": c.id,
                    "author": c.user.login,
                    "body": c.body,
                    "created_at": c.created_at.isoformat(),
                }
                for c in comments
            ],
            repository_metadata={
                "id": repo_data.id,
                "full_name": repo_data.full_name,
                "private": repo_data.private,
                "default_branch": repo_data.default_branch,
                "description": repo_data.description or "",
            },
        )

        artifact = Artifact(
            job_id=job.id,
            artifact_type="issue_data",
            content=normalized.model_dump_json(),
        )
        db.add(artifact)
        await db.commit()
        return normalized

    # -------------------------------------------------------------------------
    # Pipeline Step 1: Ingestion, Indexing & Planning (Pauses at AWAITING_APPROVAL)
    # -------------------------------------------------------------------------

    async def run_planning_phase(self, job_id: int, *, fail_job_on_error: bool = True) -> Job:
        """
        Execute the pipeline from PENDING through to AWAITING_APPROVAL.
        Always pauses at AWAITING_APPROVAL for mandatory human authorization.
        """
        async with self.session_factory() as db:
            job = await self._get_job(db, job_id)

            # Authorization gate: Validate job can start or resume planning
            WorkflowAuthorizationPolicy.authorize_start_planning(job)

            try:
                # 1. Fetching Issue
                if job.status == JobStatus.PENDING:
                    JobStateMachine.transition(job, JobStatus.FETCHING_ISSUE)
                    await db.commit()

                issue_data = await self._get_or_create_issue_data(db, job)

                # 2. Indexing Codebase (Clone repository into workspace before indexing)
                if job.status == JobStatus.FETCHING_ISSUE:
                    JobStateMachine.transition(job, JobStatus.INDEXING_CODEBASE)
                    ws_path = self.workspace_manager.create_workspace(job.id)
                    job.workspace_path = str(ws_path)
                    await db.commit()

                ws_path = Path(
                    job.workspace_path or self.workspace_manager.get_job_workspace(job.id)
                )
                canonical_host = self._resolve_canonical_git_host()
                default_branch = str(issue_data.repository_metadata.get("default_branch") or "main")
                clone_url = self._resolve_clone_url(canonical_host, job)
                cred_provider = self._get_credential_provider()
                async with cred_provider.acquire_askpass_context(
                    canonical_host, job.repo_owner, job.repo_name
                ) as askpass_ctx:
                    resolved_branch, base_sha = await self.git_service.clone_repository(
                        repo_url=clone_url,
                        workspace_path=ws_path,
                        askpass_ctx=askpass_ctx,
                        base_branch=default_branch,
                        expected_host=canonical_host,
                    )
                job.base_branch = resolved_branch
                job.base_commit_sha = base_sha

                # Persist repo_state artifact if not already recorded
                if not any(a.artifact_type == "repo_state" for a in job.artifacts):
                    db.add(
                        Artifact(
                            job_id=job.id,
                            artifact_type="repo_state",
                            content=json.dumps(
                                {
                                    "base_branch": resolved_branch,
                                    "base_commit_sha": base_sha,
                                    "clone_url": clone_url,
                                }
                            ),
                        )
                    )
                    await db.commit()

                # Index cloned workspace
                index = self.indexer.index_workspace(ws_path)
                retriever = CodebaseRetriever(index)
                query = f"{issue_data.title}\n{issue_data.body}"
                ranked_chunks = retriever.retrieve(query, top_k=10)
                codebase_context = self.context_builder.build_context(ranked_chunks)

                # 3. Planning
                if job.status == JobStatus.INDEXING_CODEBASE:
                    JobStateMachine.transition(job, JobStatus.PLANNING)
                    await db.commit()

                # Generate plan and transition to AWAITING_APPROVAL
                human_feedback = job.plan.human_feedback if job.plan else None
                await self.planning_engine.create_and_persist_plan(
                    db=db,
                    job=job,
                    issue=issue_data,
                    context=codebase_context,
                    human_feedback=human_feedback,
                )

                logger.info(
                    "Job %d paused in %s awaiting human plan approval.",
                    job.id,
                    job.status.value,
                )
                return job

            except Exception as err:
                logger.error("Job %d failed during planning phase: %s", job_id, err, exc_info=True)
                if fail_job_on_error:
                    JobStateMachine.transition(job, JobStatus.FAILED, error_message=str(err))
                    await db.commit()
                raise

    # -------------------------------------------------------------------------
    # Pipeline Step 2: Code Generation, Testing & Repair
    # -------------------------------------------------------------------------

    async def run_execution_phase(self, job_id: int, *, fail_job_on_error: bool = True) -> Job:
        """
        Execute code generation, test execution, and repair after human approval.
        Enforces that plan is approved before modifying workspace files.
        """
        async with self.session_factory() as db:
            job = await self._get_job(db, job_id)

            # Security assertion: Plan must be approved!
            PlanApprovalService.assert_can_generate_code(job)

            try:
                ws_path = Path(
                    job.workspace_path or self.workspace_manager.get_job_workspace(job.id)
                )
                issue_data = await self._get_or_create_issue_data(db, job)

                # Reconstruct ImplementationPlan from stored steps and raw_text
                assert job.plan is not None
                plan_struct = ImplementationPlan(
                    summary=job.plan.raw_text.splitlines()[0].replace(
                        "# Implementation Plan: ", ""
                    ),
                    problem_statement="See approved plan.",
                    technical_approach=job.plan.raw_text,
                    steps=[
                        ImplementationStep(
                            step_number=s.get("step_number", 1),
                            description=s.get("description", ""),
                            file_paths=s.get("file_paths", []),
                        )
                        for s in (job.plan.steps or [])
                    ],
                    test_plan="Execute automated unit tests in isolated workspace.",
                )

                # Retrieve codebase context for code generation and repair (H-02)
                index = self.indexer.index_workspace(ws_path)
                retriever = CodebaseRetriever(index)
                retrieval_query = f"{issue_data.title}\n{issue_data.body}\n{plan_struct.summary}"
                ranked_chunks = retriever.retrieve(retrieval_query, top_k=10)
                codebase_context = self.context_builder.build_context(ranked_chunks)

                # 1. Code Generation
                logger.info("Generating code for Job %d", job.id)
                gen_result = await self.code_generator.generate_code(
                    plan=plan_struct,
                    codebase_context=codebase_context,
                )

                # Apply changes safely
                modified_files, diff = self.code_generator.validate_and_apply_changes(
                    job.id, gen_result.changes
                )

                # Store diff artifact
                if diff:
                    db.add(Artifact(job_id=job.id, artifact_type="diff", content=diff))
                    await db.commit()

                # 2. Transition to RUNNING_TESTS
                JobStateMachine.transition(job, JobStatus.RUNNING_TESTS)
                await db.commit()

                # 3. Test execution and repair loop
                repair_result = await self.repair_engine.run_tests_and_repair_loop(
                    db=db,
                    job=job,
                    workspace_path=ws_path,
                    plan=plan_struct,
                    codebase_context=codebase_context,
                )

                if not repair_result.success:
                    error_msg = (
                        repair_result.error_message
                        or "Automated tests failed after repair attempts."
                    )
                    JobStateMachine.transition(job, JobStatus.FAILED, error_message=error_msg)
                    await db.commit()
                    return job

                # Refresh job state and artifacts after test-repair loop
                job = await self._get_job(db, job_id)

                # Bind approved_diff_hash to the latest verified diff artifact
                diff_arts = [a for a in job.artifacts if a.artifact_type == "diff"]
                if diff_arts:
                    job.approved_diff_hash = compute_diff_hash(diff_arts[-1].content or "")

                # 4. Tests passed -> Transition to OPENING_PR (awaiting PR authorization)
                await JobStateMachine.atomic_transition(db, job, JobStatus.OPENING_PR)
                await db.commit()

                logger.info("Job %d completed execution and is now in %s", job.id, job.status.value)
                return job

            except Exception as err:
                logger.error("Job %d failed during execution phase: %s", job_id, err, exc_info=True)
                if fail_job_on_error:
                    JobStateMachine.transition(job, JobStatus.FAILED, error_message=str(err))
                    await db.commit()
                raise

    # -------------------------------------------------------------------------
    # Pipeline Step 3: Git Branch & Pull Request Creation
    # -------------------------------------------------------------------------

    async def complete_pull_request(
        self, job_id: int, base_branch: str = "main", *, fail_job_on_error: bool = True
    ) -> Job:
        """
        Create dedicated feature branch, commit changes, and submit GitHub PR.
        Requires explicit human authorization gate.
        """
        async with self.session_factory() as db:
            job = await self._get_job(db, job_id)

            # Security assertion: PR authorization checkpoint
            WorkflowAuthorizationPolicy.authorize_pr_creation(job)

            ws_path = Path(job.workspace_path or self.workspace_manager.get_job_workspace(job.id))
            feature_branch = f"agent/issue-{job.issue_number}-{job.id}"

            # Prevent duplicate PRs if pr_url already exists
            if any(a.artifact_type == "pr_url" for a in job.artifacts):
                logger.info("Job %d already has a pr_url artifact; skipping duplicate PR.", job.id)
                return job

            # Resolve default/base branch from repo_state or issue_data if available
            resolved_base_branch = base_branch
            for art in job.artifacts:
                if art.artifact_type == "repo_state":
                    try:
                        repo_state = json.loads(art.content)
                        if repo_state.get("base_branch"):
                            resolved_base_branch = str(repo_state["base_branch"])
                    except Exception:
                        pass

            try:
                # 1. Checkout feature branch and commit
                await self.git_service.create_feature_branch(ws_path, feature_branch)
                commit_msg = f"fix({job.repo_name}): resolve #{job.issue_number}"
                commit_sha = await self.git_service.stage_and_commit(ws_path, commit_msg)

                # 2. Push feature branch using GitAskpassSession before creating PR
                canonical_host = self._resolve_canonical_git_host()
                cred_provider = self._get_credential_provider()
                async with cred_provider.acquire_askpass_context(
                    canonical_host, job.repo_owner, job.repo_name
                ) as askpass_ctx:
                    pushed_sha = await self.git_service.push_branch(
                        workspace_path=ws_path,
                        branch_name=feature_branch,
                        askpass_ctx=askpass_ctx,
                        default_branch=resolved_base_branch,
                    )

                # Persist push verification artifact & commit identity on Job
                job.feature_branch = feature_branch
                job.head_commit_sha = pushed_sha
                db.add(
                    Artifact(
                        job_id=job.id,
                        artifact_type="pr_push_state",
                        content=json.dumps(
                            {
                                "branch": feature_branch,
                                "commit_sha": commit_sha,
                                "pushed_sha": pushed_sha,
                            }
                        ),
                    )
                )
                await db.commit()

                # 3. Submit Pull Request via PRService only after verified push
                await self.pr_service.create_pull_request_for_job(
                    db=db,
                    job_id=job.id,
                    feature_branch=feature_branch,
                    base_branch=resolved_base_branch,
                )

                # Reload job
                job = await self._get_job(db, job_id)
                logger.info("Job %d fully COMPLETED with Pull Request.", job.id)
                return job

            except Exception as err:
                logger.error("Job %d failed creating pull request: %s", job_id, err, exc_info=True)
                if fail_job_on_error:
                    JobStateMachine.transition(job, JobStatus.FAILED, error_message=str(err))
                    await db.commit()
                raise

    # -------------------------------------------------------------------------
    # Background Task Management & Recovery
    # -------------------------------------------------------------------------

    def start_background_planning(self, job_id: int) -> asyncio.Task[Any]:
        """Launch planning phase asynchronously without blocking API request."""
        task = asyncio.create_task(
            self.run_planning_phase(job_id),
            name=f"job_planning_{job_id}",
        )
        self._active_tasks[job_id] = task
        task.add_done_callback(lambda _: self._active_tasks.pop(job_id, None))
        return task

    def start_background_execution(self, job_id: int) -> asyncio.Task[Any]:
        """Launch code generation & test phase asynchronously after approval."""
        task = asyncio.create_task(
            self.run_execution_phase(job_id),
            name=f"job_exec_{job_id}",
        )
        self._active_tasks[job_id] = task
        task.add_done_callback(lambda _: self._active_tasks.pop(job_id, None))
        return task

    async def cancel_job(self, job_id: int) -> Job:
        """Cancel an in-flight job durably across processes and transition to FAILED."""
        from app.orchestrator.dispatch import CancellationManager

        async with self.session_factory() as db:
            job = await self._get_job(db, job_id)

            # Security assertion: Terminal jobs cannot be cancelled
            WorkflowAuthorizationPolicy.authorize_cancellation(job)

            # Cancel running local task if active
            task = self._active_tasks.pop(job_id, None)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                logger.info("Cancelled running background task for Job %d", job_id)

            return await CancellationManager.request_cancellation(
                db, job=job, reason="Job cancelled by user."
            )

    async def recover_interrupted_jobs(self) -> int:
        """
        Inspect persisted jobs on application startup.
        Safe recovery: non-terminal jobs that were mid-flight (e.g. FETCHING_ISSUE,
        PLANNING, GENERATING_CODE) are cleanly marked for safe recovery.
        """
        recovered_count = 0
        async with self.session_factory() as db:
            stmt = select(Job).where(
                Job.status.not_in(
                    [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.AWAITING_APPROVAL]
                )
            )
            result = await db.execute(stmt)
            interrupted_jobs = result.scalars().all()

            for job in interrupted_jobs:
                original_status = job.status.value
                logger.warning(
                    "Found interrupted Job %d in state '%s'. Marking for safe recovery.",
                    job.id,
                    original_status,
                )
                # Fail cleanly with diagnostic so user can re-trigger or inspect
                job.status = JobStatus.FAILED
                job.error_message = (
                    f"Job interrupted in '{original_status}' due to process restart. "
                    "Safe recovery applied."
                )
                recovered_count += 1

            if recovered_count > 0:
                await db.commit()
                logger.info("Recovered %d interrupted jobs on startup.", recovered_count)

        return recovered_count

    async def shutdown(self) -> None:
        """Cancel and await all active background tasks during application shutdown."""
        tasks = list(self._active_tasks.values())
        self._active_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def ensure_workspace_ready(
        self, db: AsyncSession, job: Job, issue_data: NormalizedIssueData
    ) -> Path:
        """
        Verify or reconstruct the job's isolated workspace from persisted repo metadata.
        Supports worker failover when a different worker picks up a later stage on shared
        or fresh local storage (limited to single-host or shared volume deployments).
        """
        ws_path = Path(job.workspace_path or self.workspace_manager.get_job_workspace(job.id))
        if (ws_path / ".git").exists():
            return ws_path

        ws_path = self.workspace_manager.create_workspace(job.id)
        job.workspace_path = str(ws_path)
        canonical_host = self._resolve_canonical_git_host()
        default_branch = str(
            job.base_branch or issue_data.repository_metadata.get("default_branch") or "main"
        )
        clone_url = self._resolve_clone_url(canonical_host, job)
        cred_provider = self._get_credential_provider()
        async with cred_provider.acquire_askpass_context(
            canonical_host, job.repo_owner, job.repo_name
        ) as askpass_ctx:
            await self.git_service.clone_repository(
                repo_url=clone_url,
                workspace_path=ws_path,
                askpass_ctx=askpass_ctx,
                base_branch=default_branch,
                expected_host=canonical_host,
            )
        await db.commit()
        return ws_path

    async def recover_interrupted_jobs_durable(self) -> int:
        """
        Stage-aware crash recovery for durable worker orchestration:
        - Reclaims expired leases.
        - Leaves AWAITING_APPROVAL and OPENING_PR paused for human authorization.
        - Re-queues interrupted active jobs via transactional outbox without failing them.
        """
        from app.orchestrator.dispatch import TaskDispatcher
        from app.orchestrator.leases import LeaseManager

        recovered = 0
        async with self.session_factory() as db:
            await LeaseManager.reclaim_expired_leases(db)
            stmt = select(Job).where(
                Job.status.in_(
                    [
                        JobStatus.PENDING,
                        JobStatus.FETCHING_ISSUE,
                        JobStatus.INDEXING_CODEBASE,
                        JobStatus.PLANNING,
                        JobStatus.GENERATING_CODE,
                        JobStatus.RUNNING_TESTS,
                    ]
                ),
                Job.cancellation_requested.is_(False),
            )
            jobs = list((await db.execute(stmt)).scalars().all())
            for job in jobs:
                stage = (
                    "execution"
                    if job.status in (JobStatus.GENERATING_CODE, JobStatus.RUNNING_TESTS)
                    else "planning"
                )
                await TaskDispatcher.enqueue(
                    db,
                    job_id=job.id,
                    stage=stage,
                    idempotency_key=f"recover:{job.id}:{stage}:v{job.version}",
                )
                recovered += 1
            if recovered > 0:
                await db.commit()
                if self.task_queue is not None:
                    await TaskDispatcher.publish_pending_outbox(db, self.task_queue)
        return recovered
