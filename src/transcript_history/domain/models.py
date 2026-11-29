from datetime import datetime

from dictation.domain.models import RecordingSession
from pydantic import BaseModel, ConfigDict


class Segment(BaseModel):
    """1区間の認識結果 (`recognized` の `chunk_index` と文字)。

    ライブラリは区間ごとの文字を持たないため、区間の記録係
    (`SegmentRecorder`) が `recognized` から組み立てる。
    """

    model_config = ConfigDict(frozen=True)

    chunk_index: int
    text: str


class FinalizedSession(BaseModel):
    """文字起こしが完了したセッション(transcript_historyが所有する確定データ)。"""

    model_config = ConfigDict(frozen=True)

    id: str
    segments: list[Segment]
    started_at: datetime
    ended_at: datetime
    timed_out: bool

    @property
    def full_text(self) -> str:
        return "".join(seg.text for seg in self.segments if seg.text)

    @classmethod
    def from_recording(
        cls,
        session: RecordingSession,
        *,
        segments: list[Segment],
        ended_at: datetime,
        timed_out: bool,
    ) -> "FinalizedSession":
        """ライブラリの `RecordingSession` と、記録係が取り出した区間から作る。"""
        return cls(
            id=session.id,
            segments=segments,
            started_at=session.started_at,
            ended_at=ended_at,
            timed_out=timed_out,
        )
