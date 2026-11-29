from __future__ import annotations

from typing import TYPE_CHECKING

from dictation.domain.ports import SessionFinalizationHookPort

from src.transcript_history.domain.models import FinalizedSession

if TYPE_CHECKING:
    from datetime import datetime

    from dictation.domain.models import RecordingSession

    from src.transcript_history.application.pending_session_store import (
        PendingSessionStore,
    )
    from src.transcript_history.application.segment_recorder import (
        SegmentRecorder,
    )


class DictationSessionFinalizationAdapter(SessionFinalizationHookPort):
    """dictationの`SessionFinalizationHookPort`を実装し、transcript_historyへ橋渡しする唯一の接続点。

    dictationモジュールはこのクラスを`SessionFinalizationHookPort`としてのみ
    知り、transcript_history側の具象には依存しない(境界づけられたコンテキスト
    間の逆依存を避ける)。ライブラリが渡すのは基本情報だけなので、区間の文字は
    区間の記録係 (`SegmentRecorder`) から取り出して確定データを組み立てる。
    """

    def __init__(
        self,
        pending_store: PendingSessionStore,
        segment_recorder: SegmentRecorder,
    ) -> None:
        self._pending_store = pending_store
        self._segment_recorder = segment_recorder

    async def on_session_finalized(
        self, session: RecordingSession, *, ended_at: datetime, timed_out: bool
    ) -> None:
        finalized = FinalizedSession.from_recording(
            session,
            segments=self._segment_recorder.pop(session.id),
            ended_at=ended_at,
            timed_out=timed_out,
        )
        self._pending_store.add(finalized)
