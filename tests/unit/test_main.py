"""
tests/unit/test_main.py
-----------------------
Unit tests for the FastAPI application foundation, lifespan lifecycle
management, and health-check endpoint.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api.health import HealthResponse
from app.main import app, create_app, lifespan


class TestHealthEndpoint:
    """Verify behaviour, status codes, and payload safety of GET /health."""

    def test_health_check_returns_200_and_healthy(self, mocker) -> None:
        """GET /health returns HTTP 200 with predictable status payload."""
        mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        with TestClient(app) as client:
            response = client.get("/health")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        data = response.json()
        assert data == {"status": "healthy"}

        # Validate against schema
        validated = HealthResponse.model_validate(data)
        assert validated.status == "healthy"

    def test_health_check_does_not_leak_internal_details(self, mocker) -> None:
        """Health check response contains only public status without credentials or environment."""
        mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        with TestClient(app) as client:
            response = client.get("/health")

        data = response.json()
        sensitive_keys = {
            "token",
            "key",
            "password",
            "secret",
            "database_url",
            "github_token",
            "llm_api_key",
        }
        for key in data:
            assert key.lower() not in sensitive_keys

    def test_health_check_method_not_allowed(self, mocker) -> None:
        """POST /health is rejected with 405 Method Not Allowed."""
        mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        with TestClient(app) as client:
            response = client.post("/health")

        assert response.status_code == 405


class TestApplicationLifespan:
    """Verify startup and shutdown lifecycle management."""

    async def test_lifespan_invokes_init_db_and_dispose_db(self, mocker) -> None:
        """Startup calls init_db; shutdown calls dispose_db."""
        mock_init = mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mock_dispose = mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        mock_init.assert_not_awaited()
        mock_dispose.assert_not_awaited()

        async with lifespan(app):
            mock_init.assert_awaited_once()
            mock_dispose.assert_not_awaited()

        mock_dispose.assert_awaited_once()

    def test_lifespan_executes_within_testclient_context(self, mocker) -> None:
        """Entering TestClient context triggers startup; exiting triggers shutdown."""
        mock_init = mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mock_dispose = mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        with TestClient(app):
            mock_init.assert_awaited_once()
            mock_dispose.assert_not_awaited()

        mock_dispose.assert_awaited_once()

    async def test_lifespan_ensures_workspace_directory_exists(
        self, mocker, tmp_path: Path
    ) -> None:
        """Startup creates workspace_dir if it does not yet exist."""
        mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        custom_workspace = tmp_path / "custom_workspaces"
        assert not custom_workspace.exists()

        mock_settings = mocker.MagicMock()
        mock_settings.workspace_dir = custom_workspace
        mocker.patch("app.main.get_settings", return_value=mock_settings)

        async with lifespan(app):
            assert custom_workspace.exists()
            assert custom_workspace.is_dir()

    async def test_lifespan_disposes_db_on_app_runtime_exception(self, mocker) -> None:
        """dispose_db executes even when an exception is raised during application runtime."""
        mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mock_dispose = mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        class CustomRuntimeError(Exception):
            pass

        with pytest.raises(CustomRuntimeError, match="Crash during runtime"):
            async with lifespan(app):
                raise CustomRuntimeError("Crash during runtime")

        mock_dispose.assert_awaited_once()

    async def test_lifespan_disposes_db_on_init_db_failure_and_propagates(self, mocker) -> None:
        """dispose_db is attempted and original exception is propagated if init_db fails."""

        class CustomDatabaseError(Exception):
            pass

        mock_init = mocker.patch(
            "app.main.init_db",
            new_callable=AsyncMock,
            side_effect=CustomDatabaseError("Database initialization failed"),
        )
        mock_dispose = mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        with pytest.raises(CustomDatabaseError, match="Database initialization failed"):
            async with lifespan(app):
                pass

        mock_init.assert_awaited_once()
        mock_dispose.assert_awaited_once()


class TestApplicationMetadata:
    """Verify application configuration and factory initialization."""

    def test_app_metadata_configuration(self) -> None:
        """FastAPI application has expected title, version, and documentation paths."""
        test_app = create_app()
        assert test_app.title == "Agentic Software Development Workflow"
        assert test_app.version == "0.1.0"
        assert test_app.docs_url == "/docs"
        assert test_app.redoc_url == "/redoc"

    def test_app_instantiation_does_not_trigger_database_io(self, mocker) -> None:
        """Creating the app instance does not call init_db outside the lifespan."""
        mock_init = mocker.patch("app.main.init_db", new_callable=AsyncMock)
        _ = create_app()
        mock_init.assert_not_called()

    async def test_lifespan_initializes_and_cleans_up_app_scoped_clients(
        self, mocker, tmp_path: Path
    ) -> None:
        """
        Lifespan attaches GitHubClient and JobOrchestrator to app.state, keeps the HTTP
        client open during app lifetime, cancels active tasks on shutdown, and closes clients.
        """
        import asyncio

        mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mock_dispose = mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        test_app = create_app()
        started_flag = asyncio.Event()
        cancelled_flag = asyncio.Event()

        async def slow_task() -> None:
            started_flag.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled_flag.set()
                raise

        async with lifespan(test_app):
            gh_client = test_app.state.github_client
            orchestrator = test_app.state.orchestrator
            assert gh_client is not None
            assert orchestrator is not None
            assert orchestrator.github_client is gh_client
            assert gh_client._client is not None
            assert not gh_client._client.is_closed

            # Register an active background task to verify shutdown cleanup
            task = asyncio.create_task(slow_task())
            orchestrator._active_tasks[999] = task
            await started_flag.wait()

        # After shutdown: active task cancelled, GitHubClient closed, state cleared, DB disposed
        assert cancelled_flag.is_set()
        assert task.cancelled() or task.done()
        assert gh_client._client is None
        assert test_app.state.orchestrator is None
        assert test_app.state.github_client is None
        mock_dispose.assert_awaited_once()

    async def test_separate_app_instances_have_isolated_state(self, mocker) -> None:
        """Two create_app() instances must not share global mutable orchestrator/client state."""
        mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        app_a = create_app()
        app_b = create_app()

        async with lifespan(app_a), lifespan(app_b):
            assert app_a.state.orchestrator is not app_b.state.orchestrator
            assert app_a.state.github_client is not app_b.state.github_client

    async def test_health_live_and_ready_endpoints(self, mocker) -> None:
        """Verify /health/live returns 200 and /health/ready returns 200 or 503 on DB error."""
        import httpx

        from app.db.session import get_db

        mocker.patch("app.main.init_db", new_callable=AsyncMock)
        mocker.patch("app.main.dispose_db", new_callable=AsyncMock)

        test_app = create_app()
        transport = httpx.ASGITransport(app=test_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            live_resp = await ac.get("/health/live")
            assert live_resp.status_code == 200
            assert live_resp.json() == {"status": "alive"}
            assert "X-Correlation-ID" in live_resp.headers

            # Mock healthy DB
            mock_db_ok = AsyncMock()
            test_app.dependency_overrides[get_db] = lambda: mock_db_ok
            ready_ok = await ac.get("/health/ready")
            assert ready_ok.status_code == 200
            assert ready_ok.json() == {"status": "ready", "database": "ok", "queue": "ok"}

            # Mock failing DB -> 503 without leaking secrets/URLs
            mock_db_fail = AsyncMock()
            mock_db_fail.execute.side_effect = RuntimeError("postgresql://secret@host/db down")
            test_app.dependency_overrides[get_db] = lambda: mock_db_fail
            ready_fail = await ac.get("/health/ready")
            assert ready_fail.status_code == 503
            assert ready_fail.json() == {
                "status": "not_ready",
                "database": "unavailable",
                "queue": "unknown",
            }
            assert "secret" not in ready_fail.text
