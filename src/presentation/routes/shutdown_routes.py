from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, Request

if TYPE_CHECKING:
    from dictation.application.app_state import AppState
    from dictation.application.recording_session_service import (
        RecordingSessionService,
    )

    from src.shared.config.ports import SettingsRepositoryPort
    from src.shared.process.ports import ProcessShutdownerPort

router = APIRouter()


@router.post("/api/shutdown")
async def shutdown(request: Request) -> dict[str, bool]:
    app_state: AppState = request.app.state.app_state
    recording_session_service: RecordingSessionService = (
        request.app.state.recording_session_service
    )
    settings_repository: SettingsRepositoryPort = request.app.state.settings_repository
    # 終了猶予・カードの確定待ちの上限はリクエスト受付時に読む (設定画面で変更した
    # 直後の shutdown にも新しい値が効く)。
    settings = settings_repository.get()
    # 録音中なら終えたうえで、送信中のカードの確定 (session_end配信・履歴保存を
    # 含む) を待ってから shutdown を通知する。先に通知するとブラウザがSSE接続を
    # 諦め、文字起こし結果が失われる。
    await recording_session_service.shutdown(timeout=settings.stt.timeout_sec + 5)
    await app_state.broadcaster.broadcast("shutdown", {})
    shutdowner: ProcessShutdownerPort = request.app.state.shutdowner
    shutdowner.schedule(settings.shutdown_delay_sec)
    return {"ok": True}
