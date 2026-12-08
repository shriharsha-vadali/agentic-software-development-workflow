"""
app/orchestrator/retry.py
-------------------------
Failure classification and exponential-backoff retry policy for distributed workers.
Distinguishes transient infrastructure failures from non-retryable security,
authorization, or validation failures.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError
from sqlalchemy.exc import OperationalError

from app.adapters.github import (
    GitHubAPIResponseError,
    GitHubAuthError,
    GitHubNetworkError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubResourceNotFoundError,
    GitHubValidationError,
)
from app.adapters.llm import LLMAdapterError, LLMAuthError, LLMResponseError, LLMTimeoutError
from app.execution.runner import (
    CommandNotAllowedError,
    DockerUnavailableError,
    ExecutionTimeoutError,
    HostExecutionNotAllowedError,
    InvalidDockerImageError,
)
from app.orchestrator.queue import TaskQueueError
from app.services.git_credentials import GitCredentialError
from app.services.git_service import GitServiceError
from app.services.workflow_auth import WorkflowAuthorizationError

FailureClassification = Literal["retryable", "non_retryable"]


def classify_failure(exc: Exception) -> FailureClassification:
    """
    Classify an exception as 'retryable' (transient infrastructure/network/rate-limit)
    or 'non_retryable' (authorization, validation, credentials, security policy).
    """
    # Non-retryable security, auth, validation, and policy errors
    if isinstance(
        exc,
        (
            WorkflowAuthorizationError,
            LLMAuthError,
            GitHubAuthError,
            GitHubPermissionError,
            GitHubValidationError,
            GitHubResourceNotFoundError,
            GitCredentialError,
            CommandNotAllowedError,
            HostExecutionNotAllowedError,
            InvalidDockerImageError,
            ValidationError,
            ValueError,
        ),
    ):
        return "non_retryable"

    if isinstance(exc, GitServiceError):
        msg = str(exc).lower()
        if any(
            kw in msg
            for kw in (
                "prohibited",
                "unauthorized",
                "protected",
                "refusing",
                "unsupported git transport",
                "embedded credentials",
                "exceeds limit",
            )
        ):
            return "non_retryable"
        return "retryable"

    # Transient / retryable infrastructure errors
    if isinstance(
        exc,
        (
            LLMTimeoutError,
            LLMAdapterError,
            LLMResponseError,
            GitHubRateLimitError,
            GitHubNetworkError,
            TaskQueueError,
            ExecutionTimeoutError,
            DockerUnavailableError,
            OperationalError,
            TimeoutError,
            ConnectionError,
            OSError,
        ),
    ):
        return "retryable"

    if isinstance(exc, GitHubAPIResponseError):
        if exc.status_code is not None and exc.status_code >= 500:
            return "retryable"
        return "non_retryable"

    return "non_retryable"


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff with jitter and Retry-After support."""

    max_attempts: int = 3
    base_delay_seconds: float = 2.0
    max_delay_seconds: float = 60.0
    max_retry_duration_seconds: float = 600.0

    def should_retry(self, exc: Exception, attempt_number: int) -> bool:
        """Return True if the failure is retryable and attempts remain."""
        if attempt_number >= self.max_attempts:
            return False
        return classify_failure(exc) == "retryable"

    def compute_delay_seconds(
        self,
        attempt_number: int,
        retry_after: float | None = None,
        *,
        jitter: bool = True,
    ) -> float:
        """Compute bounded exponential backoff delay with optional randomized jitter."""
        if retry_after is not None and retry_after > 0:
            return float(min(retry_after, self.max_delay_seconds))
        exp = min(
            self.max_delay_seconds, self.base_delay_seconds * (2 ** max(0, attempt_number - 1))
        )
        if not jitter:
            return float(exp)
        # Full jitter between 50% and 100% of exponential delay
        return float(round(exp * (0.5 + 0.5 * random.random()), 3))
