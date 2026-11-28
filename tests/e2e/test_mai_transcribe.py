"""Azure MAI Transcribe との実クラウド通信を、本番と同じ配線で検証するE2Eテスト。

実クラウド通信を許容する (低頻度実行のため)。エンジンは `Container` が
実際の資格情報・動的設定で組み立てた `stt_engine_factory` から生成する。
そのため「Fraetorの設定がライブラリへ正しく配線され、実APIで認識できるか」の確認になる。

MAI APIの異常応答 (401/429/5xx) の分類や再送間隔は、ライブラリ側
(fraetor-dictation) の責務なのでライブラリのテストで検証している。
ここでは、送信が止まったカードを Fraetor の設定変更と再試行 API で
救えること (止まっている間は何も確定しないこと) だけを実サーバーで見る。
"""

from __future__ import annotations

import asyncio
import json
import wave
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pyperclip

from src.containers import Container
from tests.e2e.helpers import iter_sse_events

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from dictation import SttEvent

_AUDIO_DIR = Path(__file__).parent / "fixtures" / "audio"

_EXPECTED_TEXT = "今日の会議の議事録をまとめました。よろしくお願いします。"

_SESSION_END_WAIT_SEC = 30.0

# 1回目の送信も再送もタイムアウトさせ、自動リトライを打ち切らせる設定。
_STALLING_STT_SETTINGS = {
    "stt": {"mai": {"timeout_sec": 0.01}, "retry": {"max_retries": 1}}
}


class TestRealCloudCommunication:
    async def test_normal_speech_is_transcribed_via_real_api(self) -> None:
        wav_path = _AUDIO_DIR / "01_normal_speech.wav"
        with wave.open(str(wav_path), "rb") as wf:
            pcm = wf.readframes(wf.getnframes())

        queue: asyncio.Queue[SttEvent] = asyncio.Queue()
        engine = Container().stt_engine_factory()(queue)
        await engine.start()
        engine.feed_audio(pcm)
        await engine.flush(trim_before_sample=None, final=True)
        await engine.stop()

        assert not engine.is_stalled, "実クラウド通信の送信が止まった"
        assert not queue.empty(), "実クラウド通信でrecognizedイベントが届かなかった"
        event = queue.get_nowait()
        assert event.type == "recognized"
        assert event.text, "認識結果テキストが空だった"
        print(f"\n[期待発話] {_EXPECTED_TEXT}\n[認識結果] {event.text}")


class TestStalledTranscriptionRetry:
    async def test_stalled_session_is_recovered_by_manual_retry(
        self, fraetor_server_with_audio: Callable[..., str]
    ) -> None:
        """送信が止まったカードは確定されず、タイムアウトを戻して再試行すると
        実 MAI で文字起こしされて確定できる。"""
        sentinel = "停止テストの前から入っていた文字"
        pyperclip.copy(sentinel)  # type: ignore[no-untyped-call]
        base_url = fraetor_server_with_audio(
            "05_toggle_recording.wav", settings_overrides=_STALLING_STT_SETTINGS
        )

        async with (
            httpx.AsyncClient(base_url=base_url, timeout=None) as client,
            client.stream("GET", "/events") as sse_response,
        ):
            events = aiter(iter_sse_events(sse_response))
            await client.post("/api/toggle-recording")

            stalled_events = await asyncio.wait_for(
                _collect_until_session_end(events), timeout=_SESSION_END_WAIT_SEC
            )
            stalled = [
                e for e in stalled_events if e["event"] == "transcription_stalled"
            ]
            assert stalled, "transcription_stalled が届かなかった"
            assert json.loads(stalled[0]["data"])["error_kind"] == "timeout"
            session_end = json.loads(stalled_events[-1]["data"])
            assert session_end["stalled"] is True
            session_id = str(session_end["session_id"])

            # 止まっている間は確定されない (履歴もクリップボードも変わらない)
            assert (await client.get("/api/history")).json() == []
            assert pyperclip.paste() == sentinel  # type: ignore[no-untyped-call]

            settings = (await client.get("/api/settings")).json()
            settings["stt"]["mai"]["timeout_sec"] = 60
            put = await client.put("/api/settings", json=settings)
            assert put.status_code == 200
            retry = await client.post(f"/api/sessions/{session_id}/retry")
            assert retry.json() == {"accepted": True}

            retried_events = await asyncio.wait_for(
                _collect_until_session_end(events), timeout=_SESSION_END_WAIT_SEC
            )

        retried_end = json.loads(retried_events[-1]["data"])
        assert retried_end["session_id"] == session_id
        assert retried_end["stalled"] is False
        assert retried_end["retried_manually"] is True
        text = "".join(
            json.loads(e["data"])["text"]
            for e in retried_events
            if e["event"] == "recognized"
        )
        assert text, "再試行後の認識結果テキストが空だった"
        print(f"\n[再試行後の認識結果] {text}")

        async with httpx.AsyncClient(base_url=base_url) as client:
            finalize = await client.post(
                "/api/finalize-session", json={"session_id": session_id, "text": text}
            )
            assert finalize.json() == {"ok": True}
            history = (await client.get("/api/history")).json()

        assert [s["id"] for s in history] == [session_id]
        assert pyperclip.paste() == text  # type: ignore[no-untyped-call]


async def _collect_until_session_end(
    events: AsyncIterator[dict[str, str]],
) -> list[dict[str, str]]:
    """`session_end` までのイベントを集める (最後の要素が `session_end`)。"""
    collected: list[dict[str, str]] = []
    async for event in events:
        collected.append(event)
        if event["event"] == "session_end":
            return collected
    msg = "session_end イベントが届かなかった"
    raise AssertionError(msg)
