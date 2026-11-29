"""テスト全体で共用するポート実装のフェイク。"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from dictation.domain.ports import (
    AudioCapturePort,
    SessionFinalizationHookPort,
    SpeechActivityDetectorPort,
)

from src.shared.config.dynamic_settings import DynamicSettings
from src.shared.config.ports import SettingsRepositoryPort

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from dictation.domain.models import RecordingSession


class InMemorySettingsRepository(SettingsRepositoryPort):
    """ファイル I/O を伴わない `SettingsRepositoryPort` 実装。

    「`update()` した値が次回の `get()` から反映される」という永続化層の
    契約だけを満たす。JSONC の読み書き自体は
    `tests/shared/config/test_jsonc_settings_repository.py` で検証する。
    """

    def __init__(self, settings: DynamicSettings | None = None) -> None:
        self._current = settings if settings is not None else DynamicSettings()

    def get(self) -> DynamicSettings:
        return self._current

    def update(self, new_settings: DynamicSettings) -> None:
        self._current = new_settings


class NoOpSessionFinalizationHook(SessionFinalizationHookPort):
    """テスト用のno-op実装。呼び出し引数を記録するのみ。"""

    def __init__(self) -> None:
        self.calls: list[tuple[RecordingSession, datetime, bool]] = []

    async def on_session_finalized(
        self, session: RecordingSession, *, ended_at: datetime, timed_out: bool
    ) -> None:
        self.calls.append((session, ended_at, timed_out))


# 0.1 秒分の 16kHz/16bit/mono の PCM (中身は無音だが、`SpeakingVad` が発話とみなす)。
SPOKEN_PCM = b"\x00\x00" * 1600


class OneShotAudioCapture(AudioCapturePort):
    """録音開始時に `SPOKEN_PCM` を1回だけシンクへ流すマイク。"""

    async def start_recording(self, sink: Callable[[bytes], object]) -> None:
        sink(SPOKEN_PCM)

    async def stop_recording(self) -> None:
        pass


class SpeakingVad(SpeechActivityDetectorPort):
    """流された PCM を、先頭から発話しているものとみなす VAD。

    無音区切り・無音での自動終了が発火しないよう、発話時刻は生成時刻に固定する
    (テストは既定の閾値より十分短く終わる)。
    """

    def __init__(self) -> None:
        self._speech_time = time.monotonic()
        self._speech_start_sample: int | None = None

    @property
    def last_speech_time(self) -> float:
        return self._speech_time

    @property
    def last_speech_start_sample(self) -> int | None:
        return self._speech_start_sample

    def feed(self, pcm_bytes: bytes) -> None:
        self._speech_start_sample = 0
