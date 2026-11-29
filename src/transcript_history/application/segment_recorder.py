from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import OrderedDict
from typing import TYPE_CHECKING

from src.transcript_history.domain.models import Segment

if TYPE_CHECKING:
    from dictation.domain.ports import EventBroadcasterPort

logger = logging.getLogger(__name__)

_DEFAULT_MAX_SESSIONS = 100


class SegmentRecorder:
    """拡声器の `recognized` を購読し、セッションごとの区間の文字を記録する。

    ライブラリは区間ごとの文字を持たない (`recognized` を順に知らせるだけ) ため、
    履歴の `segments` に使う記録はここで持つ。確定時に `pop()` で区間番号順に
    取り出し、取り出したら捨てる。`retry_expired` (止まった音声を保持から
    外した) を受けたセッションも捨てる。確定も保持切れも来ないセッション
    (shutdown で待ちきれなかった等) に備え、直近 `max_sessions` 件を超えたら
    古いものから捨てる。

    購読はバックグラウンドタスクで進むが、確定フックは `recognized` の配信より
    後に呼ばれるだけで、タスクが追いついている保証はない。このため `pop()` は
    先に購読キューに溜まった分をその場で処理してから取り出す。
    """

    def __init__(
        self,
        broadcaster: EventBroadcasterPort,
        *,
        max_sessions: int = _DEFAULT_MAX_SESSIONS,
    ) -> None:
        self._broadcaster = broadcaster
        self._max_sessions = max_sessions
        self._sessions: OrderedDict[str, dict[int, str]] = OrderedDict()
        self._queue: asyncio.Queue[dict[str, str]] | None = None
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """購読を始める。イベントループの中で呼ぶ。"""
        if self._task is not None:
            return
        self._queue = self._broadcaster.subscribe()
        self._task = asyncio.create_task(self._consume(self._queue))

    async def stop(self) -> None:
        if self._task is None or self._queue is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._broadcaster.unsubscribe(self._queue)
        self._task = None
        self._queue = None

    def pop(self, session_id: str) -> list[Segment]:
        """セッションの区間を区間番号順に取り出し、記録から捨てる。"""
        self._drain()
        texts = self._sessions.pop(session_id, {})
        return [
            Segment(chunk_index=index, text=texts[index]) for index in sorted(texts)
        ]

    async def _consume(self, queue: asyncio.Queue[dict[str, str]]) -> None:
        while True:
            message = await queue.get()
            self._handle(message)

    def _drain(self) -> None:
        if self._queue is None:
            return
        while not self._queue.empty():
            self._handle(self._queue.get_nowait())

    def _handle(self, message: dict[str, str]) -> None:
        event = message.get("event")
        if event not in ("recognized", "retry_expired"):
            return
        try:
            data = json.loads(message["data"])
        except (KeyError, json.JSONDecodeError):
            logger.exception("Unreadable %s event", event)
            return
        if event == "retry_expired":
            self._sessions.pop(data["session_id"], None)
            return
        self._record(data["session_id"], data["chunk_index"], data["text"])

    def _record(self, session_id: str, chunk_index: int, text: str) -> None:
        texts = self._sessions.get(session_id)
        if texts is None:
            texts = {}
            self._sessions[session_id] = texts
            while len(self._sessions) > self._max_sessions:
                self._sessions.popitem(last=False)
        texts[chunk_index] = text
