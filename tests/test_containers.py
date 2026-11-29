from __future__ import annotations

import asyncio
import io
import json
import re
import wave
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
import responses
from dependency_injector import providers
from dictation import (
    GeminiSettings,
    MaiSettings,
    RecordingSessionService,
    SSEBroadcaster,
    SttRetryPolicy,
)

from src.containers import Container, _dynamic_float_fn
from src.shared.config.dynamic_settings import DynamicSettings, SttSettings
from src.shared.config.secrets_loader import Secrets
from src.transcript_history.application.finalize_session_use_case import (
    FinalizeSessionUseCase,
)
from src.transcript_history.infrastructure.jsonl_history_repository import (
    JsonlHistoryRepository,
)
from tests.fakes import (
    SPOKEN_PCM,
    InMemorySettingsRepository,
    OneShotAudioCapture,
    SpeakingVad,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_DEFINITION_PART = re.compile(
    rb'name="definition"[^\r]*\r\n(?:[^\r]+\r\n)*\r\n(.*?)\r\n--', re.DOTALL
)
_MAI_URL = re.compile(r".*/speechtotext/transcriptions:transcribe.*")
_GEMINI_CLIENT = "dictation.infrastructure.stt.gemini_transcribe_client.genai.Client"
_GEMINI_SA = "dictation.infrastructure.stt.gemini_transcribe_client.service_account"


_MAI_SECRETS = Secrets(
    mai_api_key="test-key",
    mai_endpoint="https://mai.example/",
    vertex_sa_info={},
    vertex_project="",
)

_BOTH_SECRETS = Secrets(
    mai_api_key="test-key",
    mai_endpoint="https://mai.example/",
    vertex_sa_info={"type": "service_account"},
    vertex_project="my-project",
)


def _extract_multipart_definition(body: bytes) -> dict[str, Any]:
    """multipart リクエストから definition (JSON) パートを取り出す。"""
    match = _DEFINITION_PART.search(body)
    assert match is not None, "リクエストに definition パートが含まれていない"
    parsed: dict[str, Any] = json.loads(match.group(1))
    return parsed


def _wav() -> bytes:
    bio = io.BytesIO()
    with wave.open(bio, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(SPOKEN_PCM)
    return bio.getvalue()


async def _wait_for_event(
    sub: asyncio.Queue[dict[str, str]], event: str
) -> dict[str, Any]:
    while True:
        message = await asyncio.wait_for(sub.get(), timeout=5)
        if message["event"] == event:
            data: dict[str, Any] = json.loads(message["data"])
            return data


@pytest.fixture
def gemini_generate() -> Iterator[MagicMock]:
    """Gemini への送信 (`generate_content`) を偽物にし、届いた呼び出しを返す。"""
    with patch(_GEMINI_CLIENT) as client_cls, patch(_GEMINI_SA):
        generate = client_cls.return_value.models.generate_content
        generate.return_value.text = "ジェミニ"
        yield generate


class _Recording:
    """偽のマイク・VAD で、コンテナが組み立てた録音サービスを動かす。"""

    def __init__(self, secrets: Secrets) -> None:
        self.container = Container()
        self.container.secrets.override(providers.Object(secrets))
        self.container.audio_capture.override(providers.Object(OneShotAudioCapture()))
        self.container.vad_factory.override(providers.Object(SpeakingVad))
        self.settings = self.container.settings_repository()
        self.service: RecordingSessionService = (
            self.container.recording_session_service()
        )
        self.recorder = self.container.segment_recorder()
        self.recorder.start()
        self.sub = self.container.broadcaster().subscribe()

    def use(self, **stt: Any) -> None:
        self.settings.update(DynamicSettings(stt=SttSettings(**stt)))

    async def start(self) -> str:
        await self.service.start_session()
        status = await _wait_for_event(self.sub, "status")
        session_id: str = status["session_id"]
        return session_id

    async def wait_end(self) -> dict[str, Any]:
        return await _wait_for_event(self.sub, "session_end")

    def finalized_text(self, session_id: str) -> str | None:
        finalized = self.container.pending_session_store().pop(session_id)
        return None if finalized is None else finalized.full_text

    async def close(self) -> None:
        await self.service.shutdown(timeout=1)
        await self.recorder.stop()


class TestContainer:
    def test_assembles_recording_session_service(self) -> None:
        container = Container()

        service = container.recording_session_service()

        assert isinstance(service, RecordingSessionService)

    def test_assembles_finalize_session_use_case(self) -> None:
        container = Container()

        use_case = container.finalize_session_use_case()

        assert isinstance(use_case, FinalizeSessionUseCase)

    def test_broadcaster_is_singleton(self) -> None:
        container = Container()

        assert container.broadcaster() is container.broadcaster()

    def test_broadcaster_is_sse_broadcaster(self) -> None:
        container = Container()

        assert isinstance(container.broadcaster(), SSEBroadcaster)

    def test_history_repository_uses_settings_history_dir(self) -> None:
        container = Container()

        repo = container.history_repository()

        assert isinstance(repo, JsonlHistoryRepository)

    def test_proofreader_is_none_without_vertex_credentials(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in (
            "FRAETOR_SSM_MAI_API_KEY",
            "FRAETOR_SSM_MAI_ENDPOINT",
            "FRAETOR_SSM_VERTEX_SA",
        ):
            monkeypatch.delenv(var, raising=False)
        container = Container()

        assert container.proofreader() is None

    def test_missing_credentials_for_selected_engine_raise_clear_error(self) -> None:
        """資格情報が無いエンジンを選んだ場合、設定の写しを作る時点で原因が分かる。"""
        container = Container()
        container.secrets.override(providers.Object(_MAI_SECRETS))
        container.settings_repository().update(
            DynamicSettings(stt=SttSettings(engine="gemini"))
        )
        config_fn = container.transcriber_config_fn()

        with pytest.raises(ValueError, match="Vertex AI"):
            config_fn()

    def test_engine_selection_is_read_at_each_call(self) -> None:
        """`stt.engine` を切り替えると、次の写しから別エンジンの送信先になる。

        内部属性ではなく、`genai.Client` に渡る Vertex の project / location で
        配線を確認する。
        """
        container = Container()
        container.secrets.override(providers.Object(_BOTH_SECRETS))
        config_fn = container.transcriber_config_fn()
        container.settings_repository().update(
            DynamicSettings(
                stt=SttSettings(engine="gemini", gemini=GeminiSettings(location="eu"))
            )
        )

        with patch(_GEMINI_CLIENT) as client_cls, patch(_GEMINI_SA):
            config_fn()

        kwargs = client_cls.call_args.kwargs
        assert kwargs["project"] == "my-project"
        assert kwargs["location"] == "eu"
        assert kwargs["vertexai"] is True


class TestSettingsRepositoryWiring:
    def test_settings_repository_is_singleton(self) -> None:
        """全消費側が同じインスタンスを見る (更新が伝播する前提)。"""
        container = Container()

        assert container.settings_repository() is container.settings_repository()

    def test_settings_file_lives_beside_history(self) -> None:
        container = Container()
        settings = container.settings()

        container.settings_repository()

        assert (settings.history_dir / "settings.jsonc").exists()

    def test_transcriber_config_wires_settings_into_request(self) -> None:
        """動的設定が、写しを作った時点で実際のリクエスト内容へ配線される。

        DI 配線時ではなく写しの作成時に読むこと (設定画面の変更が次の
        録音から反映されること) と、設定の項目名の取り違えがないことを、
        実際に送信される HTTP リクエストの内容で確認する。
        """
        container = Container()
        container.secrets.override(providers.Object(_MAI_SECRETS))
        config_fn = container.transcriber_config_fn()
        container.settings_repository().update(
            DynamicSettings(
                stt=SttSettings(
                    mai=MaiSettings(locale="en", transcribe_style="verbatim")
                )
            )
        )

        config = config_fn()
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                _MAI_URL,
                status=200,
                json={"combinedPhrases": [{"text": "x"}]},
            )
            config.client.transcribe(_wav())
            body = rsps.calls[0].request.body

        assert isinstance(body, bytes)
        definition = _extract_multipart_definition(body)
        assert definition["locales"] == ["en"]
        assert definition["enhancedMode"]["model"] == "MAI-Transcribe-2"
        assert definition["enhancedMode"]["modelOptions"] == {
            "transcribeStyle": "verbatim"
        }

    def test_transcriber_config_carries_timeout_and_retry(self) -> None:
        """選択中エンジンのタイムアウトとリトライ設定が、同じ時点の設定から写される。"""
        container = Container()
        container.secrets.override(providers.Object(_MAI_SECRETS))
        container.settings_repository().update(
            DynamicSettings(
                stt=SttSettings(
                    mai=MaiSettings(timeout_sec=12),
                    retry=SttRetryPolicy(max_retries=1, segment_deadline_sec=30),
                )
            )
        )

        config = container.transcriber_config_fn()()

        assert config.timeout_sec == 12
        assert config.retry == SttRetryPolicy(max_retries=1, segment_deadline_sec=30)

    def test_proofread_use_case_receives_repository(self) -> None:
        container = Container()

        use_case = container.proofread_text_use_case()

        assert use_case._settings_repository is container.settings_repository()


class TestDynamicSettingsFn:
    def test_dynamic_float_fn_reads_attribute_at_call_time(self) -> None:
        repo = InMemorySettingsRepository(DynamicSettings(vad_threshold=0.3))
        fn = _dynamic_float_fn(repo, "vad_threshold")

        repo.update(DynamicSettings(vad_threshold=0.9))

        assert fn() == 0.9


class TestRecordingSessionServiceWiring:
    """コンテナが組み立てた録音サービスを、偽のマイク・VAD・偽サーバーで動かす。

    どのエンジンに送られたかは、偽サーバー (MAI) と偽の Gemini クライアントに
    届いた呼び出しと、履歴に残る認識結果 (区間の記録係経由) で確かめる。
    """

    async def test_engine_switch_applies_only_to_new_cards(
        self, gemini_generate: MagicMock
    ) -> None:
        """録音中にエンジンを切り替えても、そのカードは元のエンジンで送る。

        次の録音のカードから新しいエンジンになる。
        """
        rec = _Recording(_BOTH_SECRETS)
        rec.use(engine="mai")
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                _MAI_URL,
                json={"combinedPhrases": [{"text": "マイ"}]},
            )
            first = await rec.start()
            rec.use(engine="gemini")
            await rec.service.stop_session()
            await rec.wait_end()
            second = await rec.start()
            await rec.service.stop_session()
            await rec.wait_end()
            mai_calls = len(rsps.calls)
        await rec.close()

        assert mai_calls == 1
        assert gemini_generate.call_count == 1
        assert rec.finalized_text(first) == "マイ"
        assert rec.finalized_text(second) == "ジェミニ"

    async def test_retry_uses_engine_selected_at_press_time(
        self, gemini_generate: MagicMock
    ) -> None:
        """MAI で止まったカードを Gemini に切り替えて再試行すると Gemini で確定する。"""
        rec = _Recording(_BOTH_SECRETS)
        rec.use(engine="mai", retry=SttRetryPolicy(max_retries=0))
        with responses.RequestsMock() as rsps:
            rsps.add(responses.POST, _MAI_URL, status=502)
            session_id = await rec.start()
            await rec.service.stop_session()
            stalled = await rec.wait_end()
            rec.use(engine="gemini")
            accepted = await rec.service.retry_session(session_id)
            done = await rec.wait_end()
            mai_calls = len(rsps.calls)
        await rec.close()

        assert stalled["stalled"] is True
        assert accepted is True
        assert done == {
            "session_id": session_id,
            "stalled": False,
            "retried_manually": True,
        }
        assert mai_calls == 1
        assert gemini_generate.call_count == 1
        assert rec.finalized_text(session_id) == "ジェミニ"

    async def test_stalled_audio_is_retained_for_retention_count(self) -> None:
        """止まった音声を再試行できる枚数は `stalled_audio_retention_count` で決まる。

        画面の表示ブロック数 (`herdr_slot_count`) とは別の設定であることも確かめる。
        """
        rec = _Recording(_MAI_SECRETS)
        rec.settings.update(
            DynamicSettings(
                herdr_slot_count=4,
                stalled_audio_retention_count=1,
                stt=SttSettings(retry=SttRetryPolicy(max_retries=0)),
            )
        )
        with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
            rsps.add(responses.POST, _MAI_URL, status=502)
            first = await rec.start()
            await rec.service.stop_session()
            await rec.wait_end()
            await rec.start()
            await rec.service.stop_session()
            expired = await _wait_for_event(rec.sub, "retry_expired")
        accepted = await rec.service.retry_session(first)
        await rec.close()

        assert expired == {"session_id": first}
        assert accepted is False

    def test_dictation_finalization_adapter_shares_pending_session_store(
        self,
    ) -> None:
        container = Container()

        adapter = container.dictation_finalization_adapter()

        assert adapter._pending_store is container.pending_session_store()
