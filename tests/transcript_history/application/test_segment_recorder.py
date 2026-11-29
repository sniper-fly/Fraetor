from __future__ import annotations

import asyncio

from dictation import SSEBroadcaster

from src.transcript_history.application.segment_recorder import SegmentRecorder
from src.transcript_history.domain.models import Segment


async def _recognized(
    broadcaster: SSEBroadcaster, session_id: str, chunk_index: int, text: str
) -> None:
    await broadcaster.broadcast(
        "recognized",
        {"session_id": session_id, "chunk_index": chunk_index, "text": text},
    )


class TestSegmentRecorder:
    async def test_pop_returns_segments_in_chunk_order(self) -> None:
        """区間番号順に取り出す (再試行で後から届く区間があっても番号で並ぶ)。"""
        broadcaster = SSEBroadcaster()
        recorder = SegmentRecorder(broadcaster)
        recorder.start()
        await _recognized(broadcaster, "s1", 1, "B")
        await _recognized(broadcaster, "s1", 0, "A")
        await _recognized(broadcaster, "s2", 0, "別")

        segments = recorder.pop("s1")

        assert segments == [
            Segment(chunk_index=0, text="A"),
            Segment(chunk_index=1, text="B"),
        ]
        await recorder.stop()

    async def test_pop_discards_the_session(self) -> None:
        broadcaster = SSEBroadcaster()
        recorder = SegmentRecorder(broadcaster)
        recorder.start()
        await _recognized(broadcaster, "s1", 0, "A")

        recorder.pop("s1")

        assert recorder.pop("s1") == []
        await recorder.stop()

    async def test_events_consumed_by_background_task_are_kept(self) -> None:
        """購読タスクが先に処理した分も、確定時に取り出せる。"""
        broadcaster = SSEBroadcaster()
        recorder = SegmentRecorder(broadcaster)
        recorder.start()
        await _recognized(broadcaster, "s1", 0, "A")
        await asyncio.sleep(0)

        assert recorder.pop("s1") == [Segment(chunk_index=0, text="A")]
        await recorder.stop()

    async def test_retry_expired_discards_the_session(self) -> None:
        broadcaster = SSEBroadcaster()
        recorder = SegmentRecorder(broadcaster)
        recorder.start()
        await _recognized(broadcaster, "s1", 0, "A")
        await broadcaster.broadcast("retry_expired", {"session_id": "s1"})

        assert recorder.pop("s1") == []
        await recorder.stop()

    async def test_keeps_only_latest_sessions(self) -> None:
        broadcaster = SSEBroadcaster()
        recorder = SegmentRecorder(broadcaster, max_sessions=2)
        recorder.start()
        await _recognized(broadcaster, "old", 0, "古")
        await _recognized(broadcaster, "mid", 0, "中")
        await _recognized(broadcaster, "new", 0, "新")

        assert recorder.pop("old") == []
        assert recorder.pop("mid") == [Segment(chunk_index=0, text="中")]
        assert recorder.pop("new") == [Segment(chunk_index=0, text="新")]
        await recorder.stop()

    async def test_stop_unsubscribes(self) -> None:
        broadcaster = SSEBroadcaster()
        recorder = SegmentRecorder(broadcaster)
        recorder.start()

        await recorder.stop()
        await _recognized(broadcaster, "s1", 0, "A")

        assert recorder.pop("s1") == []
