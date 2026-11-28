from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from dictation import MaiSettings, SSEBroadcaster
from dictation.application.app_state import AppState
from dictation.application.segment_accumulator import SegmentAccumulator
from dictation.application.transcription_job_runner import TranscriptionJobRunner
from dictation.domain.models import RecordingSession, TranscriptionJob
from dictation.domain.ports import SttCapabilities, SttEnginePort

from src.presentation.routes.shutdown_routes import shutdown as shutdown_handler
from src.shared.config.dynamic_settings import DynamicSettings, SttSettings
from tests.fakes import InMemorySettingsRepository, NoOpSessionFinalizationHook

if TYPE_CHECKING:
    from starlette.testclient import TestClient

    from src.shared.config.ports import SettingsRepositoryPort


class TestShutdown:
    def test_shutdown_returns_ok(self, client: TestClient) -> None:
        client.app.state.shutdowner = MagicMock()  # type: ignore[attr-defined]

        response = client.post("/api/shutdown")

        assert response.json() == {"ok": True}

    def test_shutdown_stops_recording_if_active(self, client: TestClient) -> None:
        client.app.state.shutdowner = MagicMock()  # type: ignore[attr-defined]
        mock_service = AsyncMock()
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]
        app_state: AppState = client.app.state.app_state  # type: ignore[attr-defined]
        app_state.recording = True

        response = client.post("/api/shutdown")

        assert response.status_code == 200
        mock_service.stop_session.assert_called_once()

    def test_shutdown_skips_stop_when_not_recording(self, client: TestClient) -> None:
        client.app.state.shutdowner = MagicMock()  # type: ignore[attr-defined]
        mock_service = AsyncMock()
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]

        response = client.post("/api/shutdown")

        assert response.status_code == 200
        mock_service.stop_session.assert_not_called()

    def test_shutdown_schedules_process_exit(self, client: TestClient) -> None:
        mock_shutdowner = MagicMock()
        client.app.state.shutdowner = mock_shutdowner  # type: ignore[attr-defined]
        repo: SettingsRepositoryPort = client.app.state.settings_repository  # type: ignore[attr-defined]

        client.post("/api/shutdown")

        mock_shutdowner.schedule.assert_called_once_with(repo.get().shutdown_delay_sec)

    def test_shutdown_reads_delay_at_request_time(self, client: TestClient) -> None:
        """設定を更新した直後の shutdown に新しい猶予時間が使われる。"""
        mock_shutdowner = MagicMock()
        client.app.state.shutdowner = mock_shutdowner  # type: ignore[attr-defined]
        repo: SettingsRepositoryPort = client.app.state.settings_repository  # type: ignore[attr-defined]
        repo.update(DynamicSettings(shutdown_delay_sec=2.5))

        client.post("/api/shutdown")

        mock_shutdowner.schedule.assert_called_once_with(2.5)


class TestShutdownWaitsForTranscriptionJobs:
    async def test_session_end_broadcasts_before_shutdown_when_job_pending(
        self,
    ) -> None:
        """処理中のジョブがある状態でshutdownしても、
        session_end (履歴保存の前提) がshutdownより先に配信される。

        TestClientは別スレッド/別イベントループでアプリを実行するため、
        ジョブのタスクとテストのイベントループが異なるとクロスループエラーに
        なる。ここでは同一イベントループ上で AppState/TranscriptionJobRunner を
        直接組み立て、ハンドラを直接呼ぶ。
        """
        broadcaster = SSEBroadcaster()
        app_state = AppState(broadcaster=broadcaster)
        accumulator = SegmentAccumulator(broadcaster)
        transcription_job_runner = TranscriptionJobRunner(
            app_state,
            accumulator,
            NoOpSessionFinalizationHook(),
            retained_sessions_fn=lambda: 4,
        )
        sub = broadcaster.subscribe()

        mock_stt = MagicMock(spec=SttEnginePort)

        async def slow_stop() -> None:
            await asyncio.sleep(0.1)

        mock_stt.stop = slow_stop
        mock_stt.is_stalled = False
        mock_stt.capabilities = SttCapabilities(streaming=False, post_processing=True)
        session = RecordingSession(
            id="pending-session", segments=[], started_at=datetime.now(tz=UTC)
        )
        job = TranscriptionJob(
            session=session,
            stt_client=mock_stt,
            event_queue=asyncio.Queue(),
            timed_out=False,
        )
        await transcription_job_runner.submit(job)

        request = MagicMock()
        request.app.state.app_state = app_state
        request.app.state.recording_session_service = AsyncMock()
        request.app.state.transcription_job_runner = transcription_job_runner
        request.app.state.shutdowner = MagicMock()
        request.app.state.settings_repository = InMemorySettingsRepository(
            DynamicSettings(stt=SttSettings(mai=MaiSettings(timeout_sec=1)))
        )

        response = await shutdown_handler(request)

        assert response == {"ok": True}
        messages = []
        while not sub.empty():
            messages.append(sub.get_nowait())
        events = [m["event"] for m in messages]
        assert "session_end" in events
        assert "shutdown" in events
        assert events.index("session_end") < events.index("shutdown")

        await transcription_job_runner.shutdown(timeout=1)
