from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dependency_injector import containers, providers
from dictation import (
    STT_ENGINE_SPECS,
    AppState,
    RecordingSessionService,
    SSEBroadcaster,
    SttCredentials,
    TranscriberConfig,
    create_audio_capture,
    create_vad,
)

from src.proofreading.application.proofread_text_use_case import ProofreadTextUseCase
from src.proofreading.infrastructure.vertex_gemini_proofreader import (
    VertexGeminiProofreader,
)
from src.shared.config.jsonc_settings_repository import JsoncSettingsRepository
from src.shared.config.secrets_loader import Secrets, load_secrets
from src.shared.config.settings import load_settings
from src.shared.herdr.socket_client import HerdrSocketClient
from src.shared.process.signal_process_shutdowner import ProcessShutdowner
from src.stt_stats.application.latency_hook_adapter import SttLatencyRecorder
from src.stt_stats.application.summarize_latency_use_case import (
    SummarizeLatencyUseCase,
)
from src.stt_stats.infrastructure.jsonl_latency_repository import (
    JsonlLatencyRepository,
)
from src.transcript_history.application.dictation_finalization_adapter import (
    DictationSessionFinalizationAdapter,
)
from src.transcript_history.application.finalize_session_use_case import (
    FinalizeSessionUseCase,
)
from src.transcript_history.application.pending_session_store import (
    PendingSessionStore,
)
from src.transcript_history.application.segment_recorder import SegmentRecorder
from src.transcript_history.infrastructure.jsonl_history_repository import (
    JsonlHistoryRepository,
)
from src.transcript_history.infrastructure.pyperclip_clipboard import (
    PyperclipClipboard,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from dictation.domain.ports import AudioCapturePort

    from src.shared.config.ports import SettingsRepositoryPort
    from src.shared.herdr.ports import HerdrClientPort

logger = logging.getLogger(__name__)


def _load_secrets_or_empty() -> Secrets:
    """シークレット取得に失敗した場合は空の Secrets にフォールバックする。

    未設定環境 (ローカル開発、テスト) でもアプリ自体は起動できるようにし、
    実際に MAI/Vertex を使う操作でのみエラーが顕在化する。
    """
    try:
        return load_secrets()
    except RuntimeError:
        logger.warning("シークレットの取得に失敗しました。空値で起動します。")
        return Secrets(
            mai_api_key="", mai_endpoint="", vertex_sa_info={}, vertex_project=""
        )


def _settings_file_path(history_dir: Path) -> Path:
    """動的設定ファイルのパスを組み立てる。

    履歴 (`history.jsonl`) と同じアプリ専用ディレクトリ配下に置く。
    E2E テストが `FRAETOR_HISTORY_DIR` を差し替えると設定ファイルも
    一緒に隔離されるため、テスト間で設定が漏れない。
    """
    return history_dir / "settings.jsonc"


def _dynamic_float_fn(
    settings_repository: SettingsRepositoryPort, attr: str
) -> Callable[[], float]:
    """`DynamicSettings` の指定属性 (float) を都度読む callable を返す。

    録音サービスは Singleton なので、値を直接渡すと起動時の値に固定されて
    しまう。呼び出し時 (録音開始時) に評価される callable を渡すことで
    「次のセッションから反映」を成立させる。dictation ライブラリが
    Fraetor固有の `DynamicSettings` を知らずに済むよう、
    `Callable[[], float]` に変換してから渡す。
    """
    return lambda: getattr(settings_repository.get(), attr)


def _retained_count_fn(
    settings_repository: SettingsRepositoryPort,
) -> Callable[[], int]:
    """止まったカードの音声を再試行のために残す枚数を都度読む。

    画面の表示ブロック数 (`herdr_slot_count`) とは別の設定にする。
    """
    return lambda: settings_repository.get().stalled_audio_retention_count


def _stt_credentials(secrets: Secrets) -> SttCredentials:
    return SttCredentials(
        mai_endpoint=secrets.mai_endpoint,
        mai_api_key=secrets.mai_api_key,
        vertex_sa_info=secrets.vertex_sa_info,
        vertex_project=secrets.vertex_project,
    )


def _stt_settings_schemas() -> dict[str, dict[str, Any]]:
    """エンジンごとの設定モデルの JSON Schema (設定画面の入力欄の元)。"""
    return {
        name: spec.settings_model.model_json_schema()
        for name, spec in STT_ENGINE_SPECS.items()
    }


def _transcriber_config_fn(
    *,
    settings_repository: SettingsRepositoryPort,
    credentials: SttCredentials,
    sample_rate: int,
) -> Callable[[], TranscriberConfig]:
    """呼ばれた時点の STT 設定から、文字起こし係に渡す設定の写しを作る関数を返す。

    ライブラリはカード作成時 (録音開始時) と手動再試行時に1回ずつ呼ぶ。
    エンジンの選択・エンジンごとの設定・タイムアウト・リトライを同じ時点の
    設定から読むため、設定画面で切り替えた内容は次の録音 (または次の
    再試行) から効き、送信中のカードには効かない。資格情報が無いエンジンを
    選んでいると `ValueError` になり、録音開始なら `error`、再試行なら
    受け付けない扱いになる。
    """

    def create() -> TranscriberConfig:
        stt = settings_repository.get().stt
        client = STT_ENGINE_SPECS[stt.engine].create(
            credentials,
            sample_rate=sample_rate,
            settings=getattr(stt, stt.engine),
        )
        return TranscriberConfig(
            client=client, timeout_sec=stt.timeout_sec, retry=stt.retry
        )

    return create


def _create_proofreader(
    *,
    vertex_sa_info: dict[str, object],
    vertex_project: str,
    vertex_location: str,
    gemini_model: str,
    proofread_prompt: str,
) -> VertexGeminiProofreader | None:
    if not vertex_sa_info:
        return None
    return VertexGeminiProofreader(
        sa_info=vertex_sa_info,
        project=vertex_project,
        location=vertex_location,
        model=gemini_model,
        prompt=proofread_prompt,
    )


class Container(containers.DeclarativeContainer):
    """アプリケーション全体のDIコンテナ。

    Presentation層はここから取得した具象/ポートインスタンスを `app.state` に
    格納して使う。FastAPI の `@inject`/`Provide[]` wiring は mypy strict との
    相性問題があるため使わない。
    """

    settings = providers.Singleton(load_settings)
    secrets = providers.Singleton(_load_secrets_or_empty)

    settings_repository = providers.Singleton(
        JsoncSettingsRepository,
        path=providers.Callable(
            _settings_file_path, history_dir=settings.provided.history_dir
        ),
    )

    templates_dir = providers.Object(Path(__file__).parent / "templates")

    audio_capture: providers.Provider[AudioCapturePort] = providers.Singleton(
        create_audio_capture,
        sample_rate=settings.provided.stt_sample_rate,
    )

    broadcaster = providers.Singleton(SSEBroadcaster)

    app_state = providers.Singleton(AppState, broadcaster=broadcaster)

    # 動的設定に依存する値 (使うエンジン/エンジンごとの設定/threshold) は
    # provider の引数として束縛せず、ファクトリ関数が呼び出し時に
    # settings_repository から読む。DI 配線時に値が固定されると設定画面の
    # 変更が反映されない。
    stt_credentials = providers.Singleton(
        _stt_credentials,
        secrets=secrets,
    )

    stt_settings_schemas = providers.Singleton(_stt_settings_schemas)

    stt_latency_repository = providers.Singleton(
        JsonlLatencyRepository, history_dir=settings.provided.history_dir
    )

    stt_latency_recorder = providers.Singleton(
        SttLatencyRecorder, repository=stt_latency_repository
    )

    summarize_latency_use_case = providers.Singleton(
        SummarizeLatencyUseCase, repository=stt_latency_repository
    )

    transcriber_config_fn = providers.Callable(
        _transcriber_config_fn,
        settings_repository=settings_repository,
        credentials=stt_credentials,
        sample_rate=settings.provided.stt_sample_rate,
    )

    vad_factory = providers.Factory(
        create_vad,
        sample_rate=settings.provided.stt_sample_rate,
        threshold_fn=providers.Callable(
            _dynamic_float_fn, settings_repository, "vad_threshold"
        ),
    ).provider

    pending_session_store = providers.Singleton(PendingSessionStore)

    segment_recorder = providers.Singleton(SegmentRecorder, broadcaster=broadcaster)

    dictation_finalization_adapter = providers.Singleton(
        DictationSessionFinalizationAdapter,
        pending_store=pending_session_store,
        segment_recorder=segment_recorder,
    )

    recording_session_service = providers.Singleton(
        RecordingSessionService,
        app_state=app_state,
        audio_capture=audio_capture,
        vad_factory=vad_factory,
        broadcaster=broadcaster,
        finalization_hook=dictation_finalization_adapter,
        transcriber_config_fn=transcriber_config_fn,
        retained_count_fn=providers.Callable(_retained_count_fn, settings_repository),
        segment_silence_sec_fn=providers.Callable(
            _dynamic_float_fn, settings_repository, "segment_silence_sec"
        ),
        max_session_duration_sec_fn=providers.Callable(
            _dynamic_float_fn, settings_repository, "max_session_duration_sec"
        ),
        silence_timeout_sec_fn=providers.Callable(
            _dynamic_float_fn, settings_repository, "silence_timeout_sec"
        ),
        latency_hook=stt_latency_recorder,
        sample_rate=settings.provided.stt_sample_rate,
    )

    history_repository = providers.Singleton(
        JsonlHistoryRepository,
        history_dir=settings.provided.history_dir,
    )

    clipboard = providers.Singleton(PyperclipClipboard)

    finalize_session_use_case = providers.Singleton(
        FinalizeSessionUseCase,
        clipboard=clipboard,
        history_repository=history_repository,
    )

    proofreader = providers.Singleton(
        _create_proofreader,
        vertex_sa_info=secrets.provided.vertex_sa_info,
        vertex_project=secrets.provided.vertex_project,
        vertex_location=settings.provided.vertex_location,
        gemini_model=settings.provided.gemini_model,
        proofread_prompt=settings.provided.proofread_prompt,
    )

    proofread_text_use_case = providers.Singleton(
        ProofreadTextUseCase,
        proofreader=proofreader,
        settings_repository=settings_repository,
    )

    shutdowner = providers.Singleton(ProcessShutdowner)

    herdr_client: providers.Provider[HerdrClientPort] = providers.Singleton(
        HerdrSocketClient
    )
