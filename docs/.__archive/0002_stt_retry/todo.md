# STT リトライ対応 (Fraetor 側) ToDo

対象は spec.md「実装順序」の手順4〜5 のうち、コード・単体テスト・docs と E2E テストコードの追加まで。
E2E の実行は含めない(全フェーズ完了後にユーザー確認のうえ行う)。
手順0(意図翻訳の削除、7aa4540)と手順1〜3(fraetor-dictation v0.5.0 リリース済み)は完了済み。

spec.md とライブラリの実際の API が食い違う箇所は
`/Users/nakai-ryo/work/Fraetor/.claude/plans/stt-retry-library-deviations.md` を優先する。

## phase1: v0.5.0 への追従とサーバー側の挙動
目的: fraetor-dictation を v0.5.0 に進め、`TranscriptionQueue` から `TranscriptionJobRunner` への置き換え・リトライ設定の配線・再試行 API・空テキストの確定・履歴の並び順までをサーバー側で閉じる。画面は触らない。

- [x] `.claude/plans/stt-retry-library-deviations.md` とライブラリの差分 (`git -C /Users/nakai-ryo/work/fraetor-dictation diff v0.4.0..v0.5.0`) を読み、spec.md からの食い違い(ランナーの引数・`start()` 廃止・`retry` が同期・`RecordingSessionService` の引数名・SSE ペイロード)を把握する
- [x] `uv add` で fraetor-dictation を tag `v0.5.0` に進める(`pyproject.toml` / `uv.lock`)
- [x] `src/shared/config/dynamic_settings.py`  # `SttSettings.retry: SttRetryPolicy`、`DynamicSettings.notify_empty_result`
- [x] `tests/shared/config/test_jsonc_settings_repository.py`  # `retry` の無い既存設定ファイルが既定値で読めること
- [x] `src/containers.py`  # `_stt_engine_factory` に `retry_policy_fn`、`transcription_job_runner`(`retained_sessions_fn`=`herdr_slot_count`)、`RecordingSessionService` の `transcription_runner`
- [x] `tests/test_containers.py`  # `stt.retry` が実際の再送回数に効くこと(偽サーバーに届いたリクエスト数で確認)、ランナーの配線
- [x] `src/presentation/app.py`  # lifespan の `start()` 削除と `app.state` の名前の追従
- [x] `src/presentation/routes/shutdown_routes.py`  # `TranscriptionJobRunner` の `shutdown` へ追従
- [x] `tests/presentation/routes/test_shutdown_routes.py`  # 同上
- [x] `src/presentation/routes/recording_routes.py`  # `POST /api/sessions/{session_id}/retry` → `{"accepted": bool}`
- [x] `tests/presentation/routes/test_recording_routes.py`  # 受付可否が返ること(ランナーは偽物)
- [x] `src/transcript_history/application/finalize_session_use_case.py`  # テキストが空(空白のみ含む)ならコピーも履歴保存もしない
- [x] `tests/transcript_history/application/test_finalize_session_use_case.py`  # 同上
- [x] `src/transcript_history/infrastructure/jsonl_history_repository.py`  # `list_all` を `started_at` の新しい順に
- [x] `tests/transcript_history/infrastructure/test_jsonl_history_repository.py`  # 保存順ではなく `started_at` 順で返ること

## phase2: 画面
目的: 設定画面の新項目と、カードの失敗・再試行・保持期限切れ・空結果の表示を `index.html` に実装し、ブラウザ E2E のテストコードを追加する。

- [x] `src/templates/index.html`  # 設定画面: 「自動リトライ回数」「1区間の文字起こし上限時間(リトライ込み)」(注記・タイムアウトより短いときの黄色警告)、「認識結果が空のとき通知する」。`notify_empty_result` のチェックボックスを置いたら `tests/presentation/routes/test_page_routes.py` の `_FORM_EXCLUDED_FIELDS` の扱い(phase1 でチェックボックスとして除外済み)と整合を確認する
- [x] `src/templates/index.html`  # カード: `failed` / `retryExpired` / `retriedManually`、SSE (`processing` / `segment_retrying` / `transcription_stalled` / `session_end` / `retry_expired`) の表示とエラートースト、[再試行]ボタン、`tryAdvanceQueue` / `evictOldBlocks` / `maybeAutoSendToHerdr` / `manualSendBlock` の変更、空結果カードの削除とトースト
- [x] `tests/e2e/test_browser_ui.py`  # 失敗表示・エラートースト・[再試行]・手動再試行後に Herdr 自動送信が走らないこと・失敗カードの送信ボタン、無音 WAV でカードが消えること(`notify_empty_result=false` ではトースト無し)

## phase3: MAI E2E と docs
目的: 実 MAI での停止→再試行の E2E テストコードを追加し、design.md を新しい挙動に書き換える。

- [x] `tests/e2e/test_mai_transcribe.py`  # 極小 `timeout_sec`・`max_retries=1` で停止 → 履歴・クリップボードが空 → `/api/settings` で戻して `/api/sessions/{id}/retry` → 確定
- [x] `tests/e2e/test_history.py`  # `TranscriptionQueue` を指すコメントの追従
- [x] `design.md`  # STT 送信の失敗時の扱い(「リトライなし」)、SSE イベント一覧、設定項目、履歴の並び順、`TranscriptionQueue` の記述
- [x] `docs/requirements.md` / `README.md`  # 失敗時の扱い・設定項目の記述があれば追従(requirements.md は 10e5dad 時点のスナップショットと明記された文書のため変更しない。README には該当記述なし)
