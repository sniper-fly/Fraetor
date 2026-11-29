from __future__ import annotations

from datetime import UTC, datetime

from dictation import SSEBroadcaster
from dictation.domain.models import RecordingSession

from src.transcript_history.application.dictation_finalization_adapter import (
    DictationSessionFinalizationAdapter,
)
from src.transcript_history.application.pending_session_store import (
    PendingSessionStore,
)
from src.transcript_history.application.segment_recorder import SegmentRecorder
from src.transcript_history.domain.models import Segment


def _make_recording_session() -> RecordingSession:
    return RecordingSession(
        id="session-1", started_at=datetime(2026, 4, 4, 14, 28, 0, tzinfo=UTC)
    )


class TestOnSessionFinalized:
    async def test_builds_segments_from_recorder(self) -> None:
        """確定時に記録係から区間を取り出し、未確定セッションとして置く。"""
        broadcaster = SSEBroadcaster()
        recorder = SegmentRecorder(broadcaster)
        recorder.start()
        store = PendingSessionStore()
        adapter = DictationSessionFinalizationAdapter(store, recorder)
        ended_at = datetime(2026, 4, 4, 14, 28, 15, tzinfo=UTC)
        await broadcaster.broadcast(
            "recognized",
            {"session_id": "session-1", "chunk_index": 0, "text": "認識結果"},
        )

        await adapter.on_session_finalized(
            _make_recording_session(), ended_at=ended_at, timed_out=False
        )

        finalized = store.pop("session-1")
        assert finalized is not None
        assert finalized.segments == [Segment(chunk_index=0, text="認識結果")]
        assert finalized.ended_at == ended_at
        assert finalized.timed_out is False
        assert recorder.pop("session-1") == []
        await recorder.stop()

    async def test_propagates_timed_out_flag(self) -> None:
        recorder = SegmentRecorder(SSEBroadcaster())
        store = PendingSessionStore()
        adapter = DictationSessionFinalizationAdapter(store, recorder)

        await adapter.on_session_finalized(
            _make_recording_session(), ended_at=datetime.now(tz=UTC), timed_out=True
        )

        finalized = store.pop("session-1")
        assert finalized is not None
        assert finalized.timed_out is True
