from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.shared.config.dynamic_settings import DynamicSettings


class TestDefaults:
    def test_defaults_match_plan(self) -> None:
        settings = DynamicSettings()

        assert settings.max_session_duration_sec == 600
        assert settings.silence_timeout_sec == 120
        assert settings.segment_silence_sec == 3.0
        assert settings.vad_threshold == 0.5
        assert settings.stt.engine == "mai"
        assert settings.stt.mai.locale == "ja"
        assert settings.stt.mai.model_name == "MAI-Transcribe-2"
        assert settings.stt.mai.transcribe_style == "clean"
        assert settings.stt.mai.timeout_sec == 60
        assert settings.stt.gemini.location == "global"
        assert settings.stt.gemini.language_code == "ja-JP"
        assert settings.proofread_timeout_sec == 15
        assert settings.shutdown_delay_sec == 0.5
        assert settings.sse_keepalive_sec == 15
        assert settings.stalled_audio_retention_count == 5


class TestSilenceThresholdValidation:
    def test_rejects_segment_silence_equal_to_timeout(self) -> None:
        with pytest.raises(ValidationError, match="segment_silence_sec"):
            DynamicSettings(silence_timeout_sec=3, segment_silence_sec=3.0)

    def test_rejects_segment_silence_greater_than_timeout(self) -> None:
        with pytest.raises(ValidationError, match="segment_silence_sec"):
            DynamicSettings(silence_timeout_sec=3, segment_silence_sec=5.0)

    def test_accepts_segment_silence_less_than_timeout(self) -> None:
        settings = DynamicSettings(silence_timeout_sec=3, segment_silence_sec=2.5)

        assert settings.segment_silence_sec == 2.5


class TestRangeValidation:
    @pytest.mark.parametrize("threshold", [-0.1, 1.1])
    def test_rejects_vad_threshold_outside_zero_to_one(self, threshold: float) -> None:
        with pytest.raises(ValidationError, match="vad_threshold"):
            DynamicSettings(vad_threshold=threshold)

    def test_accepts_zero_stalled_audio_retention_count(self) -> None:
        """0 件 (止まった音声を残さない) は有効な設定として受け付ける。"""
        settings = DynamicSettings(stalled_audio_retention_count=0)

        assert settings.stalled_audio_retention_count == 0

    def test_rejects_negative_stalled_audio_retention_count(self) -> None:
        with pytest.raises(ValidationError, match="stalled_audio_retention_count"):
            DynamicSettings(stalled_audio_retention_count=-1)

    def test_rejects_non_positive_durations(self) -> None:
        with pytest.raises(ValidationError, match="segment_silence_sec"):
            DynamicSettings(segment_silence_sec=0.0)
