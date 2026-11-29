"""MAI Transcribe / Gemini との実クラウド通信を、本番と同じ配線で検証するE2Eテスト。

実クラウド通信を許容する (低頻度実行のため)。STT クライアントは `Container` が
実際の資格情報・動的設定で組み立てた `transcriber_config_fn` から生成する。
そのため「Fraetorの設定がライブラリへ正しく配線され、実APIで認識できるか」の確認になる。

MAI APIの異常応答 (401/429/5xx) の分類や再送間隔、タイムアウトで止まったカードの
再試行は、ライブラリ側 (fraetor-dictation) の責務なのでライブラリのテストで見ている。
ここでは、中止で止めたカードは何も確定せず、設定画面でエンジンを Gemini に
切り替えてから再試行すると、押した時点のエンジンで文字起こしされて確定できることを
実サーバーで見る。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pyperclip

from src.containers import Container
from tests.e2e.helpers import iter_sse_events

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    import pytest

_AUDIO_DIR = Path(__file__).parent / "fixtures" / "audio"

_EXPECTED_TEXT = "今日の会議の議事録をまとめました。よろしくお願いします。"

_SESSION_END_WAIT_SEC = 30.0

# 録音中に区間が切り出されないよう無音区切りを長くし、中止の時点で声を
# すべて送信前の区間に残す (中止で切り出した最後の区間だけが残る)。
_NO_FLUSH_SETTINGS = {
    "segment_silence_sec": 8.0,
    "silence_timeout_sec": 10,
    "max_session_duration_sec": 20,
}

# 録音開始から中止までの時間。`01_normal_speech.wav` の発話が始まっている長さ。
_RECORD_BEFORE_CANCEL_SEC = 5.0


class TestRealCloudCommunication:
    async def test_normal_speech_is_transcribed_via_real_api(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 実行者の設定ファイルを読まず、既定の設定 (エンジンは MAI) を使う
        monkeypatch.setenv("FRAETOR_HISTORY_DIR", str(tmp_path / "history"))
        wav = (_AUDIO_DIR / "01_normal_speech.wav").read_bytes()

        config = Container().transcriber_config_fn()()
        text = await asyncio.wait_for(
            asyncio.to_thread(config.client.transcribe, wav),
            timeout=config.timeout_sec,
        )

        assert config.client.engine_name == "mai"
        assert text, "認識結果テキストが空だった"
        print(f"\n[期待発話] {_EXPECTED_TEXT}\n[認識結果] {text}")


class TestCancelAndRetryWithAnotherEngine:
    async def test_cancelled_card_is_recovered_by_retry_with_gemini(
        self, fraetor_server_with_audio: Callable[..., str], tmp_path: Path
    ) -> None:
        """録音中に中止したカードは確定されず、設定を Gemini に切り替えて
        再試行すると実 Gemini で文字起こしされて確定できる。"""
        sentinel = "中止テストの前から入っていた文字"
        pyperclip.copy(sentinel)  # type: ignore[no-untyped-call]
        base_url = fraetor_server_with_audio(
            "01_normal_speech.wav", settings_overrides=_NO_FLUSH_SETTINGS
        )

        async with (
            httpx.AsyncClient(base_url=base_url, timeout=None) as client,
            client.stream("GET", "/events") as sse_response,
        ):
            events = aiter(iter_sse_events(sse_response))
            await client.post("/api/toggle-recording")
            session_id = await asyncio.wait_for(
                _wait_recording_started(events), timeout=_SESSION_END_WAIT_SEC
            )
            await asyncio.sleep(_RECORD_BEFORE_CANCEL_SEC)

            cancel = await client.post(f"/api/sessions/{session_id}/cancel")
            assert cancel.json() == {"accepted": True}
            cancelled_events = await asyncio.wait_for(
                _collect_until_session_end(events), timeout=_SESSION_END_WAIT_SEC
            )
            names = [e["event"] for e in cancelled_events]
            assert "status" in names, "中止で録音の停止が知らされなかった"
            assert "recognized" not in names, "中止したカードの文字が届いた"
            stalled = [
                json.loads(e["data"])
                for e in cancelled_events
                if e["event"] == "transcription_stalled"
            ]
            assert [s["error_kind"] for s in stalled] == ["cancelled"]
            session_end = json.loads(cancelled_events[-1]["data"])
            assert session_end == {"session_id": session_id, "stalled": True}

            # 止まっている間は確定されない (履歴もクリップボードも変わらない)
            assert (await client.get("/api/history")).json() == []
            assert pyperclip.paste() == sentinel  # type: ignore[no-untyped-call]

            settings = (await client.get("/api/settings")).json()
            settings["stt"]["engine"] = "gemini"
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
        texts = [
            json.loads(e["data"])["text"]
            for e in retried_events
            if e["event"] == "recognized"
        ]
        text = "".join(texts)
        assert text, "再試行後の認識結果テキストが空だった"
        print(f"\n[期待発話の前半] {_EXPECTED_TEXT}\n[再試行後の認識結果] {text}")

        # 送信したのは再試行の Gemini だけ (中止前の MAI には何も送っていない)
        latency_lines = (
            (tmp_path / "history" / "stt_latency.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        engines = {json.loads(line)["engine"] for line in latency_lines if line}
        assert engines == {"gemini"}

        async with httpx.AsyncClient(base_url=base_url) as client:
            finalize = await client.post(
                "/api/finalize-session", json={"session_id": session_id, "text": text}
            )
            assert finalize.json() == {"ok": True}
            history = (await client.get("/api/history")).json()

        assert [s["id"] for s in history] == [session_id]
        assert [s["text"] for s in history[0]["segments"]] == texts
        assert pyperclip.paste() == text  # type: ignore[no-untyped-call]


async def _wait_recording_started(events: AsyncIterator[dict[str, str]]) -> str:
    """録音開始の `status` を待ち、その session_id を返す。"""
    async for event in events:
        if event["event"] != "status":
            continue
        data = json.loads(event["data"])
        if data["recording"]:
            return str(data["session_id"])
    msg = "録音開始の status イベントが届かなかった"
    raise AssertionError(msg)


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
