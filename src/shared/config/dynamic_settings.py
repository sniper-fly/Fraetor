from __future__ import annotations

from typing import Literal

from dictation.domain.stt_settings import GeminiSettings, MaiSettings, SttRetryPolicy
from pydantic import BaseModel, ConfigDict, Field, model_validator


class SttSettings(BaseModel):
    """STTの設定。使うエンジンの選択と、エンジンごとの設定を持つ。

    エンジンごとの設定モデルはライブラリが定義し (型・範囲・選択肢・既定値)、
    ここではそれを埋め込むだけにする。
    """

    model_config = ConfigDict(frozen=True)

    engine: Literal["mai", "gemini"] = "mai"
    mai: MaiSettings = MaiSettings()
    gemini: GeminiSettings = GeminiSettings()
    # 自動リトライの方針はエンジン共通 (選択中のエンジンに関わらず同じ値を使う)
    retry: SttRetryPolicy = SttRetryPolicy()

    @property
    def timeout_sec(self) -> float:
        """選択中のエンジンの1リクエストのタイムアウト (秒)。"""
        return (self.mai if self.engine == "mai" else self.gemini).timeout_sec


class DynamicSettings(BaseModel):
    """プロセス再起動なしに変更できる設定値。

    `Settings` (起動時に環境変数から1回だけ構築) と異なり、実行中に
    `SettingsRepositoryPort.update()` で差し替えられる。各値は
    「次回利用時」(セッション開始時/校正実行時/SSE接続時/shutdown時) に
    読まれるため、このモデル自体は不変で扱う。
    """

    model_config = ConfigDict(frozen=True)

    max_session_duration_sec: float = Field(default=600, gt=0)
    silence_timeout_sec: float = Field(default=120, gt=0)
    segment_silence_sec: float = Field(default=3.0, gt=0)

    vad_threshold: float = Field(default=0.5, ge=0.0, le=1.0)

    stt: SttSettings = SttSettings()

    proofread_timeout_sec: float = Field(default=15, gt=0)
    shutdown_delay_sec: float = Field(default=0.5, gt=0)
    sse_keepalive_sec: float = Field(default=15, gt=0)

    sound_enabled: bool = True
    sound_volume: float = Field(default=0.3, ge=0.0, le=1.0)

    herdr_slot_count: int = Field(default=4, gt=0)
    # 画面の表示ブロック数 (`herdr_slot_count`) とは別。止まったカードの音声を
    # 再試行のために何枚まで残すか (ライブラリの保持係に渡す)。
    stalled_audio_retention_count: int = Field(default=5, ge=0)

    # 全区間が成功したのに認識結果が空だったカードを消すとき、トーストで知らせるか
    notify_empty_result: bool = True

    @model_validator(mode="after")
    def _validate_silence_thresholds(self) -> DynamicSettings:
        """無音区切りはセッション無音タイムアウトより短くなければならない。

        逆転すると、セグメントが1度も切り出されないままセッションが
        タイムアウトで終了する (逐次文字起こしが機能しない)。
        """
        if self.segment_silence_sec >= self.silence_timeout_sec:
            msg = (
                "segment_silence_sec は silence_timeout_sec より小さい必要があります: "
                f"segment_silence_sec={self.segment_silence_sec}, "
                f"silence_timeout_sec={self.silence_timeout_sec}"
            )
            raise ValueError(msg)
        return self
