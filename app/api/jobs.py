"""
app/api/jobs.py
---------------
FastAPI router for Job lifecycle management, pagination, state transitions,
associated plans, and artifacts in the Agentic Software Development Workflow.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import Select, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.adapters.github import GitHubClient
from app.api.schemas import (
    ApprovePlanRequest,
    ArtifactResponse,
    CreateJobRequest,
    ErrorResponse,
    JobDetailResponse,
    JobResponse,
    PlanResponse,
    UpdateJobStatusRequest,
)
from app.core.auth import get_current_api_key
from app.core.config import get_settings
from app.db.models import DeadLetterTask, Job, JobStatus, TaskDispatch, TaskLease, WorkerHeartbeat
from app.db.session import AsyncSessionLocal, get_db
from app.orchestrator.dispatch import TaskDispatcher, TaskRepository
from app.orchestrator.queue import TaskQueueBackend
from app.orchestrator.state_machine import (
    InvalidTransitionError,
    JobStateMachine,
)
from app.orchestrator.workflow import JobOrchestrator
from app.services.approval import (
    InvalidJobStateForApprovalError,
    MissingPlanError,
    PlanApprovalService,
)
from app.services.idempotency import (
    IdempotencyConflictError,
    IdempotencyInProgressError,
    IdempotencyService,
)
from app.services.issue_ingestion import (
    DuplicateJobError,
    IssueIngestionService,
    PullRequestNotAllowedError,
)
from app.services.pr_service import PRAuthorizationError
from app.services.workflow_auth import (
    WorkflowAuthorizationError,
    WorkflowAuthorizationPolicy,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/jobs",
    tags=["jobs"],
    dependencies=[Depends(get_current_api_key)],
)


def get_app_github_client(request: Request) -> GitHubClient:
    """
    FastAPI dependency returning the application-scoped GitHubClient from app.state.
    Lazily initializes and caches on app.state if lifespan has not run (e.g. ASGITransport).
    """
    client: GitHubClient | None = getattr(request.app.state, "github_client", None)
    if client is None:
        settings = get_settings()
        client = GitHubClient(
            token=settings.github_token,
            base_url=settings.github_api_base_url,
            timeout=settings.github_timeout_seconds,
        )
        request.app.state.github_client = client
    return client


def get_task_queue(request: Request) -> TaskQueueBackend | None:
    """Return application-scoped TaskQueueBackend from app.state if configured."""
    return getattr(request.app.state, "task_queue", None)


def get_orchestrator(
    request: Request,
    github_client: GitHubClient = Depends(get_app_github_client),
) -> JobOrchestrator:
    """
    FastAPI dependency returning the application-scoped JobOrchestrator from app.state.
    Preserves _active_tasks across requests and keeps GitHubClient open for background tasks.
    """
    orchestrator: JobOrchestrator | None = getattr(request.app.state, "orchestrator", None)
    if orchestrator is None:
        orchestrator = JobOrchestrator(
            session_factory=AsyncSessionLocal,
            github_client=github_client,
            task_queue=getattr(request.app.state, "task_queue", None),
        )
        request.app.state.orchestrator = orchestrator
    return orchestrator


def _job_detail_query(job_id: int) -> Select[Job]:
    """Construct an async select statement eagerly loading relationships."""
    return (
        select(Job)
        .options(selectinload(Job.plan), selectinload(Job.artifacts))
        .where(Job.id == job_id)
        .execution_options(populate_existing=True)
    )


# =============================================================================
# Job Endpoints
# =============================================================================


@router.post(
    "",
    response_model=JobDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new workflow job",
    description=(
        "Initiates a new agent workflow for a validated GitHub issue. "
        "Enforces duplicate detection for currently active (non-terminal) jobs."
    ),
    responses={
        status.HTTP_201_CREATED: {
            "model": JobDetailResponse,
            "description": "Job successfully created in PENDING state.",
        },
        status.HTTP_409_CONFLICT: {
            "model": ErrorResponse,
            "description": "An active job already exists for the specified issue.",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Validation error on issue or repository URL parameters.",
        },
    },
)
async def create_job(
    payload: CreateJobRequest,
    db: AsyncSession = Depends(get_db),
) -> JobDetailResponse:
    """Create a new Job in PENDING status if no active job exists for the target issue."""
    # Check for existing active (non-terminal) jobs for this issue
    active_stmt = select(Job).where(
        func.lower(Job.repo_owner) == payload.repo_owner.lower(),
        func.lower(Job.repo_name) == payload.repo_name.lower(),
        Job.issue_number == payload.resolved_issue_number,
        Job.status.not_in([JobStatus.COMPLETED, JobStatus.FAILED]),
    )
    result = await db.execute(active_stmt)
    existing_job = result.scalars().first()

    if existing_job is not None:
        logger.warning(
            "Conflict: active job #%s exists for %s/%s#%s with status %s",
            existing_job.id,
            payload.repo_owner,
            payload.repo_name,
            payload.resolved_issue_number,
            existing_job.status.value,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"An active job (#{existing_job.id}) already exists for "
                f"{payload.repo_owner}/{payload.repo_name}#{payload.resolved_issue_number} "
                f"with status '{existing_job.status.value}'."
            ),
        )

    new_job = Job(
        issue_url=payload.canonical_issue_url,
        repo_owner=payload.repo_owner,
        repo_name=payload.repo_name,
        issue_number=payload.resolved_issue_number,
        status=JobStatus.PENDING,
    )
    db.add(new_job)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        logger.warning(
            "IntegrityError: duplicate active job for %s/%s#%s: %s",
            payload.repo_owner,
            payload.repo_name,
            payload.resolved_issue_number,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"An active job already exists for "
                f"{payload.repo_owner}/{payload.repo_name}#{payload.resolved_issue_number}."
            ),
        ) from exc
    except Exception:
        await db.rollback()
        raise

    # Re-query with eager loading to guarantee no MissingGreenlet during serialization
    res = await db.execute(_job_detail_query(new_job.id))
    created_job = res.scalars().one()

    logger.info("Created job #%s for %s", created_job.id, created_job.issue_url)
    return JobDetailResponse.model_validate(created_job)


@router.get(
    "",
    response_model=list[JobResponse],
    status_code=status.HTTP_200_OK,
    summary="List workflow jobs with pagination",
    description="Returns a paginated list of jobs ordered by creation timestamp descending.",
    responses={
        status.HTTP_200_OK: {
            "model": list[JobResponse],
            "description": "Paginated list of workflow jobs.",
        },
    },
)
async def list_jobs(
    limit: Annotated[
        int, Query(ge=1, le=100, description="Maximum number of items to return")
    ] = 20,
    offset: Annotated[int, Query(ge=0, description="Number of items to skip")] = 0,
    job_status: Annotated[
        JobStatus | None, Query(alias="status", description="Filter by status")
    ] = None,
    db: AsyncSession = Depends(get_db),
) -> list[JobResponse]:
    """Retrieve workflow jobs with offset/limit pagination and optional status filter."""
    stmt = select(Job).order_by(Job.created_at.desc(), Job.id.desc())
    if job_status is not None:
        stmt = stmt.where(Job.status == job_status)
    stmt = stmt.offset(offset).limit(limit)

    result = await db.execute(stmt)
    return [JobResponse.model_validate(j) for j in result.scalars().all()]


@router.get(
    "/{job_id}",
    response_model=JobDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve job details by ID",
    description="Returns full job details including plan and artifacts via eager loading.",
    responses={
        status.HTTP_200_OK: {
            "model": JobDetailResponse,
            "description": "Job details found.",
        },
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "Job not found.",
        },
    },
)
async def get_job(
    job_id: Annotated[int, Path(gt=0, description="Positive integer job identifier")],
    db: AsyncSession = Depends(get_db),
) -> JobDetailResponse:
    """Retrieve a single job with all related plan and artifact records."""
    result = await db.execute(_job_detail_query(job_id))
    job = result.scalars().first()

    if job is None:
        logger.debug("Job #%s not found", job_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job with id {job_id} not found.",
        )

    return JobDetailResponse.model_validate(job)


@router.patch(
    "/{job_id}/status",
    response_model=JobDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Update job status with state machine transition validation",
    description=(
        "Transitions the job status. Validates that the requested transition "
        "is permitted by the agent state machine and workflow authorization policies."
    ),
    responses={
        status.HTTP_200_OK: {
            "model": JobDetailResponse,
            "description": "Job status updated successfully.",
        },
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "Job not found.",
        },
        status.HTTP_409_CONFLICT: {
            "model": ErrorResponse,
            "description": "Invalid state machine transition requested.",
        },
    },
)
async def update_job_status(
    payload: UpdateJobStatusRequest,
    job_id: Annotated[int, Path(gt=0, description="Positive integer job identifier")],
    db: AsyncSession = Depends(get_db),
) -> JobDetailResponse:
    """Advance or fail a job's status according to the valid state machine transition map."""
    result = await db.execute(_job_detail_query(job_id))
    job = result.scalars().first()

    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job with id {job_id} not found.",
        )

    try:
        await JobStateMachine.atomic_transition(
            db,
            job,
            payload.status,
            payload.error_message,
            is_external=True,
        )
    except (InvalidTransitionError, WorkflowAuthorizationError) as exc:
        logger.warning(
            "Invalid transition requested for job #%s: %s -> %s: %s",
            job_id,
            job.status.value,
            payload.status.value,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    res = await db.execute(_job_detail_query(job_id))
    updated_job = res.scalars().one()
    logger.info("Job #%s status updated to %s", job_id, updated_job.status.value)
    return JobDetailResponse.model_validate(updated_job)


@router.get(
    "/{job_id}/plan",
    response_model=PlanResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve implementation plan for a job",
    description="Returns the implementation plan associated with the specified job.",
    responses={
        status.HTTP_200_OK: {
            "model": PlanResponse,
            "description": "Implementation plan found.",
        },
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "Job or plan not found.",
        },
    },
)
async def get_job_plan(
    job_id: Annotated[int, Path(gt=0, description="Positive integer job identifier")],
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """Retrieve the plan associated with the given job ID."""
    stmt = select(Job).options(selectinload(Job.plan)).where(Job.id == job_id)
    result = await db.execute(stmt)
    job = result.scalars().first()

    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job with id {job_id} not found.",
        )

    if job.plan is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No plan found for job {job_id}.",
        )

    return PlanResponse.model_validate(job.plan)


@router.get(
    "/{job_id}/artifacts",
    response_model=list[ArtifactResponse],
    status_code=status.HTTP_200_OK,
    summary="Retrieve generated artifacts for a job",
    description="Returns all artifacts generated during the lifecycle of the job.",
    responses={
        status.HTTP_200_OK: {
            "model": list[ArtifactResponse],
            "description": "List of artifacts produced by the job.",
        },
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "Job not found.",
        },
    },
)
async def get_job_artifacts(
    job_id: Annotated[int, Path(gt=0, description="Positive integer job identifier")],
    db: AsyncSession = Depends(get_db),
) -> list[ArtifactResponse]:
    """Retrieve all artifacts associated with the given job ID."""
    stmt = select(Job).options(selectinload(Job.artifacts)).where(Job.id == job_id)
    result = await db.execute(stmt)
    job = result.scalars().first()

    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job with id {job_id} not found.",
        )

    return [ArtifactResponse.model_validate(art) for art in job.artifacts]


@router.post(
    "/{job_id}/approve",
    response_model=JobDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Approve or reject implementation plan",
    description=(
        "Human-in-the-loop approval endpoint. Validates that the job is in "
        "AWAITING_APPROVAL state before updating plan status and transitioning the job."
    ),
    responses={
        status.HTTP_200_OK: {
            "model": JobDetailResponse,
            "description": "Plan reviewed and job state transitioned.",
        },
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "Job or plan not found.",
        },
        status.HTTP_409_CONFLICT: {
            "model": ErrorResponse,
            "description": "Job is not in AWAITING_APPROVAL state or already reviewed.",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "model": ErrorResponse,
            "description": "Validation error on approval decision or missing feedback.",
        },
    },
)
async def approve_plan(
    payload: ApprovePlanRequest,
    job_id: Annotated[int, Path(gt=0, description="Positive integer job identifier")],
    db: AsyncSession = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    api_key: Annotated[str | None, Depends(get_current_api_key)] = None,
) -> JobDetailResponse | JSONResponse:
    """Approve or reject the plan for a job in AWAITING_APPROVAL state."""
    idem_record = None
    if idempotency_key is not None:
        try:
            idem_record, replay = await IdempotencyService.begin_or_replay(
                db,
                key=idempotency_key,
                caller_scope=IdempotencyService.compute_caller_scope(api_key),
                operation=f"POST:/jobs/{job_id}/approve",
                request_hash=IdempotencyService.compute_request_hash(payload),
                ttl_seconds=get_settings().idempotency_ttl_seconds,
            )
            if replay is not None:
                return replay
        except (IdempotencyConflictError, IdempotencyInProgressError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    job = (await db.execute(_job_detail_query(job_id))).scalars().first()
    if job is None:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job with id {job_id} not found.",
        )

    try:
        updated_job = await PlanApprovalService.review_plan(
            db=db,
            job_id=job_id,
            decision=payload.decision,
            feedback=payload.feedback,
        )
    except MissingPlanError as exc:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except (InvalidJobStateForApprovalError, WorkflowAuthorizationError) as exc:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    resp_model = JobDetailResponse.model_validate(updated_job)
    await IdempotencyService.complete(db, idem_record, status.HTTP_200_OK, resp_model)
    return resp_model


@router.post(
    "/ingest",
    status_code=status.HTTP_201_CREATED,
    response_model=JobDetailResponse,
    summary="Ingest GitHub issue, normalize, and launch autonomous planning",
)
async def ingest_job(
    payload: CreateJobRequest,
    db: AsyncSession = Depends(get_db),
    github_client: GitHubClient = Depends(get_app_github_client),
    orchestrator: JobOrchestrator = Depends(get_orchestrator),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    api_key: Annotated[str | None, Depends(get_current_api_key)] = None,
) -> JobDetailResponse | JSONResponse:
    """Ingest issue directly from GitHub API and queue background planning."""
    idem_record = None
    if idempotency_key is not None:
        try:
            idem_record, replay = await IdempotencyService.begin_or_replay(
                db,
                key=idempotency_key,
                caller_scope=IdempotencyService.compute_caller_scope(api_key),
                operation="POST:/jobs/ingest",
                request_hash=IdempotencyService.compute_request_hash(payload),
                ttl_seconds=get_settings().idempotency_ttl_seconds,
            )
            if replay is not None:
                return replay
        except (IdempotencyConflictError, IdempotencyInProgressError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    ingestion_service = IssueIngestionService(github_client)
    try:
        job, _ = await ingestion_service.ingest_issue(
            db=db,
            owner=payload.repo_owner,
            repo=payload.repo_name,
            issue_number=payload.resolved_issue_number,
        )
    except DuplicateJobError as err:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err)) from err
    except PullRequestNotAllowedError as err:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        ) from err
    except Exception:
        await IdempotencyService.abort(db, idem_record)
        raise

    # Launch planning via durable outbox when task_queue is active, else in-process fallback
    task_queue = orchestrator.task_queue
    if task_queue is not None:
        await TaskDispatcher.enqueue(
            db,
            job_id=job.id,
            stage="planning",
            idempotency_key=f"ingest:{job.id}:planning",
            max_attempts=get_settings().task_max_attempts,
        )
        await db.commit()
        await TaskDispatcher.publish_pending_outbox(db, task_queue)
    else:
        orchestrator.start_background_planning(job.id)

    res = await db.execute(_job_detail_query(job.id))
    detail = res.scalars().one()
    resp_model = JobDetailResponse.model_validate(detail)
    await IdempotencyService.complete(db, idem_record, status.HTTP_201_CREATED, resp_model)
    return resp_model


@router.post(
    "/{job_id}/start",
    status_code=status.HTTP_200_OK,
    response_model=JobDetailResponse,
    summary="Start or resume background planning phase for a job",
)
async def start_job(
    job_id: Annotated[int, Path(gt=0, description="Positive integer job identifier")],
    db: AsyncSession = Depends(get_db),
    orchestrator: JobOrchestrator = Depends(get_orchestrator),
) -> JobDetailResponse:
    """Trigger the background planning phase for a pending or indexing job."""
    job = (await db.execute(_job_detail_query(job_id))).scalars().first()
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found."
        )

    try:
        WorkflowAuthorizationPolicy.authorize_start_planning(job)
    except WorkflowAuthorizationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    task_queue = orchestrator.task_queue
    if task_queue is not None:
        await TaskDispatcher.enqueue(
            db,
            job_id=job.id,
            stage="planning",
            idempotency_key=f"start:{job.id}:planning:v{job.version}",
            max_attempts=get_settings().task_max_attempts,
        )
        await db.commit()
        await TaskDispatcher.publish_pending_outbox(db, task_queue)
    else:
        orchestrator.start_background_planning(job.id)
    return JobDetailResponse.model_validate(job)


@router.post(
    "/{job_id}/execute",
    status_code=status.HTTP_200_OK,
    response_model=JobDetailResponse,
    summary="Trigger execution phase for an approved job",
)
async def execute_job(
    job_id: Annotated[int, Path(gt=0, description="Positive integer job identifier")],
    db: AsyncSession = Depends(get_db),
    orchestrator: JobOrchestrator = Depends(get_orchestrator),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    api_key: Annotated[str | None, Depends(get_current_api_key)] = None,
) -> JobDetailResponse | JSONResponse:
    """Trigger background code generation and sandboxed test execution for approved job."""
    idem_record = None
    if idempotency_key is not None:
        try:
            idem_record, replay = await IdempotencyService.begin_or_replay(
                db,
                key=idempotency_key,
                caller_scope=IdempotencyService.compute_caller_scope(api_key),
                operation=f"POST:/jobs/{job_id}/execute",
                request_hash=IdempotencyService.compute_request_hash({"job_id": job_id}),
                ttl_seconds=get_settings().idempotency_ttl_seconds,
            )
            if replay is not None:
                return replay
        except (IdempotencyConflictError, IdempotencyInProgressError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    job = (await db.execute(_job_detail_query(job_id))).scalars().first()
    if job is None:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found."
        )

    try:
        WorkflowAuthorizationPolicy.authorize_execution(job)
    except WorkflowAuthorizationError as exc:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    task_queue = orchestrator.task_queue
    if task_queue is not None:
        await TaskDispatcher.enqueue(
            db,
            job_id=job.id,
            stage="execution",
            idempotency_key=f"execute:{job.id}:execution:v{job.version}",
            max_attempts=get_settings().task_max_attempts,
        )
        await db.commit()
        await TaskDispatcher.publish_pending_outbox(db, task_queue)
    else:
        orchestrator.start_background_execution(job.id)
    resp_model = JobDetailResponse.model_validate(job)
    await IdempotencyService.complete(db, idem_record, status.HTTP_200_OK, resp_model)
    return resp_model


@router.post(
    "/{job_id}/approve-pr",
    status_code=status.HTTP_200_OK,
    response_model=JobDetailResponse,
    summary="Authorize and submit GitHub Pull Request for verified job",
)
async def approve_pr(
    job_id: Annotated[int, Path(gt=0, description="Positive integer job identifier")],
    db: AsyncSession = Depends(get_db),
    orchestrator: JobOrchestrator = Depends(get_orchestrator),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    api_key: Annotated[str | None, Depends(get_current_api_key)] = None,
) -> JobDetailResponse | JSONResponse:
    """Human authorization checkpoint to commit and open remote Pull Request."""
    idem_record = None
    if idempotency_key is not None:
        try:
            idem_record, replay = await IdempotencyService.begin_or_replay(
                db,
                key=idempotency_key,
                caller_scope=IdempotencyService.compute_caller_scope(api_key),
                operation=f"POST:/jobs/{job_id}/approve-pr",
                request_hash=IdempotencyService.compute_request_hash({"job_id": job_id}),
                ttl_seconds=get_settings().idempotency_ttl_seconds,
            )
            if replay is not None:
                return replay
        except (IdempotencyConflictError, IdempotencyInProgressError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    job = (await db.execute(_job_detail_query(job_id))).scalars().first()
    if job is None:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found."
        )

    try:
        WorkflowAuthorizationPolicy.authorize_pr_creation(job)
    except (PRAuthorizationError, WorkflowAuthorizationError) as exc:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    try:
        updated = await orchestrator.complete_pull_request(job_id)
    except (PRAuthorizationError, WorkflowAuthorizationError) as exc:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as err:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(err)
        ) from err

    res = await db.execute(_job_detail_query(updated.id))
    resp_model = JobDetailResponse.model_validate(res.scalars().one())
    await IdempotencyService.complete(db, idem_record, status.HTTP_200_OK, resp_model)
    return resp_model


@router.post(
    "/{job_id}/cancel",
    status_code=status.HTTP_200_OK,
    response_model=JobDetailResponse,
    summary="Cancel an active job",
)
async def cancel_job(
    job_id: Annotated[int, Path(gt=0, description="Positive integer job identifier")],
    db: AsyncSession = Depends(get_db),
    orchestrator: JobOrchestrator = Depends(get_orchestrator),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    api_key: Annotated[str | None, Depends(get_current_api_key)] = None,
) -> JobDetailResponse | JSONResponse:
    """Cancel an in-flight job, terminating tasks and marking status as FAILED."""
    idem_record = None
    if idempotency_key is not None:
        try:
            idem_record, replay = await IdempotencyService.begin_or_replay(
                db,
                key=idempotency_key,
                caller_scope=IdempotencyService.compute_caller_scope(api_key),
                operation=f"POST:/jobs/{job_id}/cancel",
                request_hash=IdempotencyService.compute_request_hash({"job_id": job_id}),
                ttl_seconds=get_settings().idempotency_ttl_seconds,
            )
            if replay is not None:
                return replay
        except (IdempotencyConflictError, IdempotencyInProgressError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    job = (await db.execute(_job_detail_query(job_id))).scalars().first()
    if job is None:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found."
        )

    try:
        WorkflowAuthorizationPolicy.authorize_cancellation(job)
    except WorkflowAuthorizationError as exc:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    try:
        cancelled = await orchestrator.cancel_job(job_id)
    except WorkflowAuthorizationError as exc:
        await IdempotencyService.abort(db, idem_record)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    res = await db.execute(_job_detail_query(cancelled.id))
    resp_model = JobDetailResponse.model_validate(res.scalars().one())
    await IdempotencyService.complete(db, idem_record, status.HTTP_200_OK, resp_model)
    return resp_model


@router.get(
    "/metrics/orchestration",
    status_code=status.HTTP_200_OK,
    summary="Operational orchestration metrics",
)
async def get_orchestration_metrics(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | float | None]:
    """Return queue depth, worker heartbeats, leases, outbox, DLQ, and cancellation counts."""
    from datetime import UTC, datetime

    now = datetime.now(UTC).replace(tzinfo=None)
    task_queue = getattr(request.app.state, "task_queue", None)
    queue_depth = await task_queue.queue_depth() if task_queue is not None else 0

    active_workers = (
        await db.execute(
            select(func.count())
            .select_from(WorkerHeartbeat)
            .where(WorkerHeartbeat.status == "active")
        )
    ).scalar_one()
    latest_hb = (await db.execute(select(func.max(WorkerHeartbeat.last_heartbeat_at)))).scalar_one()
    heartbeat_age_seconds = (
        round((now - latest_hb).total_seconds(), 2) if latest_hb is not None else None
    )

    active_leases = (
        await db.execute(
            select(func.count()).select_from(TaskLease).where(TaskLease.status == "active")
        )
    ).scalar_one()
    expired_leases = (
        await db.execute(
            select(func.count()).select_from(TaskLease).where(TaskLease.status == "expired")
        )
    ).scalar_one()
    outbox_pending = (
        await db.execute(
            select(func.count())
            .select_from(TaskDispatch)
            .where(TaskDispatch.outbox_status == "pending")
        )
    ).scalar_one()
    dead_letter_count = (
        await db.execute(select(func.count()).select_from(DeadLetterTask))
    ).scalar_one()
    cancelled_jobs = (
        await db.execute(
            select(func.count()).select_from(Job).where(Job.cancellation_requested.is_(True))
        )
    ).scalar_one()

    return {
        "queue_depth": queue_depth,
        "active_workers": int(active_workers),
        "latest_worker_heartbeat_age_seconds": heartbeat_age_seconds,
        "active_leases": int(active_leases),
        "expired_leases": int(expired_leases),
        "outbox_pending": int(outbox_pending),
        "dead_letter_count": int(dead_letter_count),
        "cancellation_count": int(cancelled_jobs),
    }


@router.post(
    "/dlq/{dlq_id}/replay",
    status_code=status.HTTP_200_OK,
    summary="Replay a dead-lettered task",
)
async def replay_dead_letter_task(
    dlq_id: Annotated[int, Path(gt=0, description="Dead-letter record identifier")],
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Re-queue a dead-lettered task for controlled administrative replay."""
    task_queue = getattr(request.app.state, "task_queue", None)
    try:
        replayed = await TaskRepository.replay_dead_letter(db, dlq_id=dlq_id, queue=task_queue)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return {
        "task_id": replayed.id,
        "job_id": replayed.job_id,
        "stage": replayed.stage,
        "task_status": replayed.task_status,
    }
