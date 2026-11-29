from __future__ import annotations

from datetime import UTC, datetime

from dictation.domain.models import RecordingSession

from src.transcript_history.domain.models import FinalizedSession, Segment


class TestFinalizedSession:
    def test_from_recording_combines_session_and_segments(self) -> None:
        """基本情報はライブラリの `RecordingSession`、区間は記録係の区間から作る。"""
        recording = RecordingSession(
            id="s1", started_at=datetime(2026, 4, 4, 14, 28, 0, tzinfo=UTC)
        )
        ended_at = datetime(2026, 4, 4, 14, 28, 15, tzinfo=UTC)
        segments = [Segment(chunk_index=0, text="テスト")]

        finalized = FinalizedSession.from_recording(
            recording, segments=segments, ended_at=ended_at, timed_out=True
        )

        assert finalized.id == "s1"
        assert finalized.segments == segments
        assert finalized.started_at == recording.started_at
        assert finalized.ended_at == ended_at
        assert finalized.timed_out is True

    def test_full_text_assembled_from_segments(self) -> None:
        finalized = FinalizedSession(
            id="s1",
            segments=[
                Segment(chunk_index=0, text="A"),
                Segment(chunk_index=1, text="B"),
            ],
            started_at=datetime.now(tz=UTC),
            ended_at=datetime.now(tz=UTC),
            timed_out=False,
        )

        assert finalized.full_text == "AB"
