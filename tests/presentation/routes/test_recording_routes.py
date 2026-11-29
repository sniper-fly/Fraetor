from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from src.presentation.routes.recording_routes import events as events_handler
from src.shared.config.dynamic_settings import DynamicSettings
from tests.fakes import InMemorySettingsRepository

if TYPE_CHECKING:
    from dictation.application.app_state import AppState
    from starlette.testclient import TestClient


class TestToggleRecording:
    def test_starts_recording(self, client: TestClient) -> None:
        mock_service = AsyncMock()
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]

        response = client.post("/api/toggle-recording")

        assert response.status_code == 200
        mock_service.start_session.assert_called_once()

    def test_stops_recording(self, client: TestClient) -> None:
        mock_service = AsyncMock()
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]
        app_state: AppState = client.app.state.app_state  # type: ignore[attr-defined]
        app_state.recording = True

        response = client.post("/api/toggle-recording")

        assert response.status_code == 200
        mock_service.stop_session.assert_called_once()

    def test_returns_recording_state(self, client: TestClient) -> None:
        mock_service = AsyncMock()
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]

        response = client.post("/api/toggle-recording")

        assert response.json() == {"recording": False}


class TestRetrySession:
    def test_returns_accepted_when_service_accepts(self, client: TestClient) -> None:
        mock_service = AsyncMock()
        mock_service.retry_session.return_value = True
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]

        response = client.post("/api/sessions/abc/retry")

        assert response.status_code == 200
        assert response.json() == {"accepted": True}
        mock_service.retry_session.assert_called_once_with("abc")

    def test_returns_not_accepted_when_service_rejects(
        self, client: TestClient
    ) -> None:
        mock_service = AsyncMock()
        mock_service.retry_session.return_value = False
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]

        response = client.post("/api/sessions/abc/retry")

        assert response.status_code == 200
        assert response.json() == {"accepted": False}


class TestCancelSession:
    def test_returns_accepted_when_service_accepts(self, client: TestClient) -> None:
        mock_service = AsyncMock()
        mock_service.cancel_session.return_value = True
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]

        response = client.post("/api/sessions/abc/cancel")

        assert response.status_code == 200
        assert response.json() == {"accepted": True}
        mock_service.cancel_session.assert_called_once_with("abc")

    def test_returns_not_accepted_when_service_rejects(
        self, client: TestClient
    ) -> None:
        mock_service = AsyncMock()
        mock_service.cancel_session.return_value = False
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]

        response = client.post("/api/sessions/abc/cancel")

        assert response.status_code == 200
        assert response.json() == {"accepted": False}


class TestEventsSSE:
    async def test_sends_keepalive(self, client: TestClient) -> None:
        """keepalive間隔経過後にkeepaliveイベントが生成される。"""
        app_state: AppState = client.app.state.app_state  # type: ignore[attr-defined]
        request = MagicMock()
        request.app.state.app_state = app_state
        request.app.state.settings_repository = InMemorySettingsRepository(
            DynamicSettings(sse_keepalive_sec=0.05)
        )

        response = await events_handler(request)

        async def _first_event() -> object:
            async for event in response.body_iterator:
                return event
            return None  # pragma: no cover

        event = await asyncio.wait_for(_first_event(), timeout=3)
        assert event == {"event": "keepalive", "data": ""}
