# Fraetor v0.6.0 追従 ToDo

対象は spec.md のうち Fraetor 側(「設計: Fraetor」「テスト > Fraetor」、実装順序の手順4)だけ。
ライブラリ側(手順2〜3)は fraetor-dictation v0.6.0 としてリリース済み。E2E の実行(手順5)は含めない。
ブランチは `feat/v060-host`(作成済み)。
spec.md と `.claude/plans/stt-v060-library-deviations.md` が食い違う箇所は deviations を優先する。
どのフェーズも、終えた時点で mypy・pytest・import-linter が通ること。

## phase1: v0.6.0 への追従(設定・DI・再試行ルート・区間の記録係・履歴)
目的: ライブラリを v0.6.0 に上げ、旧部品(runner・accumulator・relay・coordinator・`create_stt_engine`)をやめて
新しい `RecordingSessionService` で今の機能を動かす。`RecordingSession` から segments が無くなるので、
区間の記録係と履歴の組み立て直しもこのフェーズで閉じる。

- [x] `.claude/plans/stt-v060-library-deviations.md` と fraetor-dictation の `git diff v0.5.1..v0.6.0`(公開口・README・`docs/boundary.md`)を読み、spec.md との食い違いを把握する
- [x] `uv add` で fraetor-dictation を v0.6.0 のタグに進める
- [x] `src/shared/config/dynamic_settings.py`  # `stalled_audio_retention_count`(既定 5、ge=0)
- [x] `tests/shared/config/test_dynamic_settings.py`  # 既定値と、この項目の無い旧設定ファイルの読み込み
- [x] `src/transcript_history/application/segment_recorder.py`  # 新設。`recognized` を session_id ごとに `{chunk_index: text}` で記録、`retry_expired` で破棄、直近 100 セッションまで、取り出したら破棄
- [x] `tests/transcript_history/application/test_segment_recorder.py`
- [x] `src/transcript_history/domain/models.py`  # `FinalizedSession.from_recording` を、segments の無い `RecordingSession` と記録係の区間から作る形に。履歴の `segments` の保存形式は変えない
- [x] `src/transcript_history/application/dictation_finalization_adapter.py`  # 確定時に記録係から区間を取り出す
- [x] `tests/transcript_history/domain/test_models.py`
- [x] `tests/transcript_history/application/test_dictation_finalization_adapter.py`
- [x] `src/containers.py`  # `transcriber_config_fn`(呼ばれた時点の `settings.stt` から `STT_ENGINE_SPECS[engine].create` で作る)・`retained_count_fn`・記録係の購読タスク。旧プロバイダを削除
- [x] `tests/test_containers.py`  # 録音中にエンジンを切り替えると新しいカードだけ新エンジン、再試行は押した時点のエンジン(偽サーバーに届くリクエストで確認)
- [x] `src/presentation/routes/recording_routes.py`  # retry の呼び先を `retry_session` に。`stop_session` の新しい引数に合わせる
- [x] `src/presentation/routes/shutdown_routes.py`  # 旧部品の参照を新しい `shutdown` に合わせる
- [x] `src/presentation/routes/herdr_routes.py`・`src/presentation/app.py`・`src/stt_stats/application/latency_hook_adapter.py`  # v0.6.0 の公開口に合わせる(必要な箇所のみ)
- [x] `tests/presentation/routes/test_recording_routes.py`
- [x] `tests/presentation/routes/test_shutdown_routes.py`
- [x] 設定画面に「止まった音声の保持数」(件)と注記を出す(`src/templates/index.html` の設定フォーム部分のみ)

## phase2: 中止・校正の写し・宛先ごとの確定順(API と画面)
目的: 中止 API と校正 API の `timeout_sec` を足し、画面を新しい SSE とカード単位の写しに合わせる。
ブラウザ E2E のテストコードもここで書く(実行はしない)。

- [x] `src/presentation/routes/recording_routes.py`  # `POST /api/sessions/{session_id}/cancel` → `{"accepted": bool}`
- [x] `tests/presentation/routes/test_recording_routes.py`  # 中止の受付可否
- [x] `src/proofreading/application/proofread_text_use_case.py`  # `execute(text, *, timeout_sec=None)`
- [x] `src/presentation/routes/proofread_routes.py`・`src/presentation/schemas/`  # 任意の `timeout_sec`
- [x] `tests/proofreading/application/test_proofread_text_use_case.py`
- [x] `tests/presentation/routes/test_proofread_routes.py`
- [x] `src/templates/index.html`  # 宛先キーごとの確定順、カード作成時の校正の写し(手動再試行で写し直し)、[中止]ボタンと「中止しました」(エラートーストなし)、`recognized` の `chunk_index`、理由 `cancelled`→「中止」
- [x] `tests/presentation/routes/test_page_routes.py`  # 画面の変更に関わる既存の検証があれば追従
- [x] `tests/e2e/test_browser_ui.py`  # 別タブ宛てが待たされない・同じタブ宛ては待つ・宛先なしは録音順・中止表示・校正オフの後でも録音開始時の設定で校正

## phase3: 実クラウド E2E のテストコードと docs
目的: 実 MAI / Vertex の E2E を新しい構成に合わせ、設計文書と issue を実装に揃える(E2E の実行はしない)。

- [x] `tests/e2e/conftest.py`・`tests/e2e/e2e_entrypoint.py`  # 新しい DI・設定への追従(必要な箇所のみ)
- [x] `tests/e2e/test_mai_transcribe.py`  # 録音中に中止 → 止まったカード → Gemini に切り替えて再試行 → Gemini で確定。v0.5.1 の「止まる → 再試行」を新構成に追従
- [x] `tests/e2e/test_history.py`  # 履歴の segments が記録係経由で残ること
- [x] `design.md`(リポジトリ直下)  # STT 送信の構成、SSE、設定、確定の順番、校正、履歴の segments、中止
- [x] `docs/issues/0006`・`0010`・`0011`  # 関連記述を新しい構成に合わせる
- [x] `CLAUDE.md`  # dictation モジュール節の `SegmentLifecycleHookPort` など、v0.6.0 で消えた名前の記述を直す
