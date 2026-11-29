from __future__ import annotations

import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from dictation import (
    AppState,
    MaiSettings,
    RecordingSessionService,
    SSEBroadcaster,
    SttClientPort,
    SttRetryPolicy,
    TranscriberConfig,
)

from src.presentation.routes.shutdown_routes import shutdown as shutdown_handler
from src.shared.config.dynamic_settings import DynamicSettings, SttSettings
from tests.fakes import (
    InMemorySettingsRepository,
    NoOpSessionFinalizationHook,
    OneShotAudioCapture,
    SpeakingVad,
)

if TYPE_CHECKING:
    from dictation.domain.events import SttErrorKind
    from starlette.testclient import TestClient

    from src.shared.config.ports import SettingsRepositoryPort


class _SlowClient(SttClientPort):
    """少し待ってから文字を返す STT クライアント (shutdown 時に送信中にする)。"""

    @property
    def engine_name(self) -> str:
        return "slow"

    def transcribe(self, wav: bytes) -> str:
        time.sleep(0.1)
        return "遅い"

    def classify_error(self, exc: BaseException) -> tuple[SttErrorKind, int | None]:
        return "other", None


class TestShutdown:
    def test_shutdown_returns_ok(self, client: TestClient) -> None:
        client.app.state.shutdowner = MagicMock()  # type: ignore[attr-defined]

        response = client.post("/api/shutdown")

        assert response.json() == {"ok": True}

    def test_shutdown_waits_for_cards_with_stt_timeout_margin(
        self, client: TestClient
    ) -> None:
        """録音の終了とカードの確定待ちを録音サービスに任せる。

        待つ上限は STT のタイムアウト+5秒。
        """
        client.app.state.shutdowner = MagicMock()  # type: ignore[attr-defined]
        mock_service = AsyncMock()
        client.app.state.recording_session_service = mock_service  # type: ignore[attr-defined]
        repo: SettingsRepositoryPort = client.app.state.settings_repository  # type: ignore[attr-defined]
        repo.update(DynamicSettings(stt=SttSettings(mai=MaiSettings(timeout_sec=7))))

        response = client.post("/api/shutdown")

        assert response.status_code == 200
        mock_service.shutdown.assert_called_once_with(timeout=12)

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


class TestShutdownWaitsForCards:
    async def test_session_end_broadcasts_before_shutdown_when_card_pending(
        self,
    ) -> None:
        """送信中のカードがある状態でshutdownしても、
        session_end (履歴保存の前提) がshutdownより先に配信される。

        TestClientは別スレッド/別イベントループでアプリを実行するため、
        カードのタスクとテストのイベントループが異なるとクロスループエラーに
        なる。ここでは同一イベントループ上で録音サービスを直接組み立て、
        ハンドラを直接呼ぶ。
        """
        broadcaster = SSEBroadcaster()
        app_state = AppState(broadcaster=broadcaster)
        service = RecordingSessionService(
            app_state=app_state,
            audio_capture=OneShotAudioCapture(),
            vad_factory=SpeakingVad,
            broadcaster=broadcaster,
            finalization_hook=NoOpSessionFinalizationHook(),
            transcriber_config_fn=lambda: TranscriberConfig(
                client=_SlowClient(), timeout_sec=5, retry=SttRetryPolicy()
            ),
            retained_count_fn=lambda: 5,
            segment_silence_sec_fn=lambda: 3.0,
            max_session_duration_sec_fn=lambda: 600,
            silence_timeout_sec_fn=lambda: 120,
        )
        sub = broadcaster.subscribe()
        await service.start_session()

        request = MagicMock()
        request.app.state.app_state = app_state
        request.app.state.recording_session_service = service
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
