# STT 失敗時の自動リトライ・手動再試行 実装プラン

## Context

バッチ STT (MAI / Gemini) の送信が一時的な通信エラー (例: `SSL: UNEXPECTED_EOF_WHILE_READING`)
で失敗すると、現状は次のことが起きる。

- 例外はログに出るだけで、その区間のテキストは失われる。音声も送信前にバッファから外されており、再送できない
  (`batch_wav_engine.py` の `_extract_pending_wav` が送信前に送信済み位置を進め、`stop()` は送信前にバッファを消す)
- 失敗と「話していない(空結果)」が区別されず、空文字がクリップボードを上書きし、履歴に保存される
- azure-core の既定リトライは POST の接続エラーを再送しない(`_retry.py` の allowlist に POST が無い)。
  google-genai は `retry_options` 未指定だと一切リトライしない
- 録音中の途中送信 (flush) の HTTP 応答待ち中に停止を押すと、`AudioPipelineCoordinator.stop` が
  `_flush_lock` で応答を待つため、停止・次の録音開始がその間ブロックされる

これを、区間を直列に送る送信係 (カードごと) と自動リトライ・手動再試行で解消する。

対話で確定した要点 (変更しないこと):

| 論点 | 決定 |
|---|---|
| カード内の区間 | 厳密に直列。前の区間が成功するまで後ろの区間は送らない。テキストは成功順 = 区間順に末尾へ足すだけ |
| カード間 | 独立・並列に処理する。1枚のリトライが他のカードの文字起こしを止めない |
| 録音・停止 | 区間の切り出しは送信を待たない。停止は即座に返り、次の録音をすぐ開始できる |
| 自動リトライの対象 | タイムアウト、通信エラー、HTTP 408/429/5xx、分類不能な例外。それ以外の HTTP 4xx (401 等) は即座に手動待ち |
| リトライ回数 | 1区間あたり最大 `max_retries` 回 (既定 3、設定画面で変更可)。間隔は 2秒→4秒→8秒… (2×2^n) |
| 区間の上限時間 | 「1区間の文字起こし上限時間(リトライ込み)」既定 300秒、設定画面で変更可。区間の初回送信開始から数える |
| 1回の送信の待ち時間 | `min(エンジンのタイムアウト, 上限時間の残り)`。上限 ≥ タイムアウトの制約は課さない(設定画面に注記と警告表示のみ) |
| 自動リトライの打ち切り | 回数を使い切った/次の待ち時間が上限の残りを超える/再送しても無駄なエラー。いずれもカードに[再試行]ボタン |
| 手動再試行 | 止まった区間から順に送り直す(その区間の回数・上限はリセット)。同時押し・複数ウィンドウからの重複はサーバーで1回に絞る |
| 失敗中の確定処理 | 成功するまでコピー・履歴保存・Herdr 送信をしない。後ろのカードの確定処理は止めない |
| 失敗カードの送信ボタン | 有効。textarea の今の中身を送る(校正は通さない)。中身が空なら無効。送った後も[再試行]は残す(残りの区間を救うため) |
| エラーの通知 | 止まったときは毎回トーストを出す。カード上の表示とトーストに例外メッセージ(先頭200文字)を添える |
| 結果が空のカード | 全区間成功で文字が空なら、カードを消し、コピー・履歴・Herdr 送信をしない。トースト「認識結果がありませんでした」は設定「認識結果が空のとき通知する」(既定オン)で切り替える。止まったカードは空でも消さない |
| 成功後 | 自動リトライで成功 → 通常どおり (Herdr 自動送信あり)。手動再試行で成功 → クリップボードのみ、Herdr は手動送信ボタン |
| 音声の保持 | メモリのみ。直近 `herdr_slot_count` 枚のカードのうち失敗したものだけ。古くなったら捨てて再試行不可にする。失敗カードを画面に固定しない |
| リロード時の復元 | 対象外 (docs/issues/0006) |
| 履歴 | 成功時のみ保存。一覧は `started_at` の新しい順に並べる(後から成功したカードも時系列の位置に出る) |
| タイムアウト後の裏スレッド | `to_thread` の通信は止められないので放置し、遅れた結果は捨てる(料金の二重発生は許容) |

進め方: fraetor-dictation を先に変更・テスト・タグ付け (`v0.5.0`、ポートの非互換変更を含むためマイナーを上げる)・push し、
Fraetor 側で `uv add` してタグを進める。

## 設計: fraetor-dictation (v0.5.0)

### domain

**`domain/stt_settings.py`** に追加:

```python
class SttRetryPolicy(BaseModel):
    model_config = ConfigDict(frozen=True)
    max_retries: int = Field(default=3, ge=0)
    segment_deadline_sec: float = Field(default=300, gt=0)
```

**`domain/events.py`**:

- `RecognizedEvent` に `chunk_index: int` を追加
- 追加: `SegmentRetryingEvent(type="segment_retrying", chunk_index, attempt, max_retries, wait_sec, error_kind, status_code)`
  — 失敗して `wait_sec` 後に `attempt` 回目の再送をすることの通知
- 追加: `TranscriptionStalledEvent(type="transcription_stalled", chunk_index, error_kind, status_code, message)`
  — 自動リトライを打ち切って止まったことの通知。`message` は最後の例外の `str(exc)` の先頭200文字
  (タイムアウトは `"timeout after {秒}s"`)
- `error_kind: Literal["timeout", "network", "http", "other"]`、`status_code: int | None`
- `SttEvent` の判別共用体に2つを加える

**`domain/ports.py`** の `SttEnginePort` を次の契約に変える(バッチ型しか実装が無いので、それに合わせて単純化する):

| メソッド | 契約 |
|---|---|
| `flush(*, trim_before_sample, final=False) -> int \| None` | 未送信の音声を1区間として切り出し、送信待ちリストに積む。HTTP を待たずに返る。戻り値は区間番号(セッション内で0始まり連番)、送る音声が無ければ `None`。`final=True` は停止時の最後の区間(応答時間の `phase="stop"` に使う) |
| `stop()` | これ以上区間は来ない。送信待ちリストが空になるか、止まる(stalled)まで待つ |
| `resume()` | 止まった区間から送信を再開し、空になるか再び止まるまで待つ |
| `is_stalled: bool` (property) | 止まっていて手動再試行待ちか |

`discard_pending_audio()` は廃止する(停止時に切り出さなければ送られないため不要)。

`SegmentLifecycleHookPort` を、区間番号とセッションIDで対応付ける形に変える(区間の送信が停止後や次の録音中にずれ込むため、
「直前の flush と次の recognized が1:1」という今の前提が崩れる):

- `on_speech_start(session_id: str)` — 未送信区間で最初の発話開始を検出した直後
- `on_segment_cut(session_id: str, chunk_index: int)` — 区間を切り出した直後
- `on_flush` / `reset` は廃止

このフックは「音声側でいつ何が起きたか」だけを知らせる汎用の口で、意図を読む材料(スクリーンショット・VS Code・Chrome 拡張等)
には依存しない。Fraetor の意図翻訳を先に削除するため、v0.5.0 時点ではホスト側の利用者はいないが、将来の材料取得の実装が
そのまま乗れるよう残す(削除すると同じものを作り直すことになる)。検証はライブラリのテストで行う。

`RecognizedTextTransformPort.transform(session_id, text, chunk_index)` に `chunk_index` を追加する。

`SttEngineSpecPort.create(...)` に `retry_policy_fn: Callable[[], SttRetryPolicy]` を追加する。

### infrastructure: `BatchWavSttEngine`

区間の切り出し・送信待ちリスト・直列送信・リトライをこの基底クラスに持たせる(MAI / Gemini 共通)。

- `flush()`: 今と同じ切り出し(`trim_before_sample` の扱いも同じ)をして WAV 化し、`_chunks` (deque) に
  `(chunk_index, wav, phase)` を積む。止まっていなければ送信タスク `_drain_task` が無いときだけ起動する。即座に返る
- `_drain()`: `_chunks` の先頭を `_send_with_retry` で送り、成功したら取り出して(テキストがあれば)
  `RecognizedEvent(text, chunk_index)` をキューに積み、次へ。止まったら `_stalled=True` で抜ける
- `_send_with_retry(chunk)`:
  1. 初回送信の直前に `deadline = now + policy.segment_deadline_sec`(`retry_policy_fn()` をここで読む)
  2. 1回の待ち時間 `min(settings_fn().timeout_sec, deadline - now)` で `asyncio.wait_for(asyncio.to_thread(...))`
     (タイムアウトは試行ごとに `settings_fn` から読む。設定を直してから手動再試行すれば新しい値が効く)
  3. 失敗したら試行ごとに応答時間フックへ `succeeded=False` で通知(今と同じ)し、`_classify_error(exc)` で分類
  4. 打ち切り条件: 再送しても無駄な HTTP 4xx(408/429 以外)/ 再送回数が `max_retries` に達した / `now + wait > deadline`。
     打ち切ったら `TranscriptionStalledEvent` を積む
  5. 続けるなら `SegmentRetryingEvent` を積んで `wait = 2 * 2**n` 秒待ち、再送
- `stop()`: バッファ(生 PCM)を解放し、`_drain_task` の完了を待つ(無ければ、止まっていない限り起動して待つ)
- `resume()`: `_stalled=False` にして `_drain` を起動し、完了を待つ。先頭区間の回数と上限はリセットされる
- `_classify_error(exc) -> (error_kind, status_code)`: `TimeoutError` は基底で `timeout`。それ以外はエンジンで実装:
  - MAI: `azure.core.exceptions.HttpResponseError` → `http` + `status_code`、`ServiceRequestError` / `ServiceResponseError` → `network`、その他 → `other`
  - Gemini: `google.genai.errors.APIError` → `http` + `.code`、`httpx.TransportError` → `network`、その他 → `other`
- WAV の区間データは、送信成功で手放す。止まったエンジンは手動再試行に備えて区間データを持ち続ける(破棄はランナーがエンジンごと手放す)

`specs.py` の `MaiEngineSpec` / `GeminiEngineSpec` は `settings_fn` と `retry_policy_fn` をエンジンへそのまま渡す。
後方互換ファクトリ `create_stt_engine` は既定の `SttRetryPolicy()` を使う。

### application

**`AudioPipelineCoordinator`**

- `start(session_id)` でセッションIDを受け取り、フック呼び出しに使う
- `_flush_segment`: 切り出し(`flush`)だけを `_flush_lock` 下で行い、戻り値の区間番号で `on_segment_cut` を呼ぶ。HTTP を待たない
- `stop()`: マイク停止 → 監視停止 → 未送信区間に新しい発話があれば `flush(trim_before_sample=..., final=True)` で
  最後の区間を切り出して `on_segment_cut`。無ければ何もしない。`_flush_lock` は切り出しの直列化のためだけに残り、HTTP 応答は待たない

**`TranscriptionJobRunner`**(`TranscriptionQueue` を置き換える。直列キューではなくなるため改名)

- `submit(job)`: ジョブごとに `_run(job, manual=False)` タスクを起動して即座に返る。セッションIDを投入順リストに記録し、
  `_evict_expired()` を呼ぶ
- `_run(job, manual)`:
  1. `processing` を配信
  2. イベントキューを読み続ける消費タスクを起動(`SegmentAccumulator.handle_event` に渡す。リトライ中・止まった通知もリアルタイムに流す)
  3. `await stt.stop()`(手動再試行では `await stt.resume()`)
  4. 消費タスクを止め、キューの残りを `drain`
  5. `processing_done` を配信
  6. `stt.is_stalled` なら止まったジョブとして `_stalled[session_id]` に保持し、`session_end {stalled: true}` を配信。確定フックは呼ばない
  7. 成功なら確定フック(`ended_at` は初回停止時刻)を呼び、`_stalled` から外し、
     `session_end {stalled: false, retried_manually: manual}` を配信
- `retry(session_id) -> bool`: `_stalled` に無い、または実行中なら `False`。それ以外は実行中にして `_run(job, manual=True)` を起動し `True`
- `_evict_expired()`: 投入順リストの直近 `retained_sessions_fn()` 件に含まれない止まったジョブを捨て、`retry_expired {session_id}` を配信
- `shutdown(timeout)`: 実行中タスクの完了を `timeout` まで待ち、残りはキャンセル
- 1件の処理の例外はログに出して握りつぶす(今と同じ。他のカードを止めない)

**`SegmentAccumulator.handle_event`**

- `RecognizedEvent`: `transform(session_id, text, chunk_index)` を通して追記し、`recognized` を配信(今と同じ)
- `SegmentRetryingEvent` → `segment_retrying {session_id, attempt, max_retries, wait_sec, error_kind, status_code}` を配信
- `TranscriptionStalledEvent` → `transcription_stalled {session_id, error_kind, status_code, message}` を配信

**`RecordingSessionService`**: `audio_pipeline.start(session.id)` を呼ぶ。`stop_session` は `runner.submit(job)`。

公開口 (`__init__.py` の `__all__`) に `SttRetryPolicy`、`SegmentRetryingEvent`、`TranscriptionStalledEvent`、
`TranscriptionJobRunner` を加え、`TranscriptionQueue` を外す。

### docs

- `docs/boundary.md` の実例に「STT 失敗時の自動リトライ・失敗区間の保持と再送はライブラリ、再試行ボタン・保持件数の値・
  成功後の Herdr 送信の扱いはホスト」を追記する
- `SttEnginePort` の docstring(「失敗してもテキストを失うだけ」)を新しい契約に書き換える

## 設計: Fraetor

### 設定

- `SttSettings` に `retry: SttRetryPolicy = SttRetryPolicy()` を追加する(エンジン設定と同じく、ライブラリのモデルを埋め込む)。
  既存の設定ファイルは既定値で読める
- 設定画面の STT セクションに2項目を追加する(表示ラベル・単位はホストの責務)
  - 「自動リトライ回数」(回)
  - 「1区間の文字起こし上限時間(リトライ込み)」(秒)。注記「各送信はタイムアウトとこの上限の短い方で打ち切ります」。
    選択中エンジンの `timeout_sec` より短いときだけ黄色の警告を出す(保存は止めない)

- `DynamicSettings` に `notify_empty_result: bool = True` を追加し、設定画面に「認識結果が空のとき通知する」チェックボックスを置く

### 確定処理 (`FinalizeSessionUseCase`)

確定するテキストが空(空白のみを含む)なら、クリップボードへのコピーと履歴保存をしない。
画面は空のカードでも `/api/finalize-session` を呼ぶので、`PendingSessionStore` に取り残しは出ない。

### DI (`src/containers.py`)

- `_stt_engine_factory` が `retry_policy_fn=lambda: settings_repository.get().stt.retry` を `create()` に渡す
- `transcription_queue` を `transcription_job_runner = providers.Singleton(TranscriptionJobRunner, ..., retained_sessions_fn=...herdr_slot_count)` に置き換え、
  起動・shutdown の呼び出し元(`app.py` の lifespan 等)も追従する

### HTTP

`POST /api/sessions/{session_id}/retry` → `runner.retry(session_id)` を呼び `{"accepted": bool}` を返す(`recording_routes.py`)。

### 意図翻訳の削除(リトライ対応より前に、独立した変更として行う)

スクリーンショットによる意図翻訳は使っておらず(遅い・不正確・プロンプト調整が必要で汎用性が無い)、将来は VS Code / Chrome
拡張などの専用の材料取得で作り直す方針のため、Fraetor から削除する。ライブラリのフックは残す(上記)。

- 削除: `src/intent_translation/` 一式、`tests/intent_translation/`、`containers.py` の関連プロバイダ
  (`screenshot_capture` / `segment_screenshot_pairer` / `intent_translator` / `intent_translation_use_case` /
  `intent_translation_dictation_adapter`)。`AudioPipelineCoordinator` の `segment_lifecycle_hook` と
  `SegmentAccumulator` の `text_transform` は渡さない(既定の `None`)
- 削除: `DynamicSettings` の `intent_translation_enabled` / `screenshot_monitor_index` / `intent_translation_timeout_sec`、
  設定画面の該当項目、`updateIntentTranslationUI` 等の画面側の表示。`DynamicSettings` は `extra` 未指定(Pydantic 既定の
  ignore)なので、保存済みの設定ファイルに残った旧項目は読み込み時に無視される(テストで確認する)
- 削除: `Settings` の `intent_translation_model_name` / `intent_translation_prompt` と既定プロンプト定数
- 削除: `mss`(意図翻訳でしか使っていない)を `uv remove`。`pyproject.toml` の mypy の `mss.*` 上書きと、import-linter の
  契約に列挙された `src.intent_translation` を外す
- `design.md` / `docs/current/spec.md` / README の意図翻訳の記述を削除し、「将来は専用の材料取得で作り直す。タイミングの口は
  ライブラリのフックにある」と1行残す
- v0.4.0 のライブラリのままで完結する(フックを渡さないだけ)

### 履歴

`JsonlHistoryRepository.list_all` を `started_at` の新しい順に並べ替える(保存は今と同じく追記)。

### 画面 (`src/templates/index.html`)

カードの状態に `failed`(止まって再試行待ち)、`retryExpired`、`retriedManually` を追加する。

| SSE | 画面の動き |
|---|---|
| `processing` | `failed=false` にし、「文字起こし中...」を表示(他のウィンドウから再試行された場合もこれで追従する) |
| `segment_retrying` | 「⟳ 再試行中 (attempt/max_retries) — {理由}」を表示 |
| `transcription_stalled` | カードに「⚠ 文字起こしに失敗しました({理由}: {message})」を表示し、同じ内容のエラートーストを出す |
| `session_end {stalled: true}` | `ended=true, failed=true`。[再試行]ボタンを出す。送信ボタンは textarea が空でなければ有効 |
| `session_end {stalled: false}` | `ended=true`、`retriedManually` を記録し、`tryAdvanceQueue` へ |
| `retry_expired` | [再試行]ボタンを無効にし「音声の保持期限が切れました」を表示 |

- 理由の表示: `timeout`→「タイムアウト」、`network`→「通信エラー」、`http`→「HTTP {status_code}」、`other`→「エラー」
- `tryAdvanceQueue` は `failed` のカードを飛ばして次へ進む。`evictOldBlocks` は `finalized || failed` のカードを押し出せる
- [再試行]: `POST /api/sessions/{id}/retry`。`accepted=false` なら `retry_expired` と同じ表示にする。状態の切り替えは SSE で行う
- `maybeAutoSendToHerdr` は `retriedManually` のカードでは自動送信しない(確定処理のクリップボードコピーのみ)
- 失敗カードの送信: `manualSendBlock` は textarea の今の中身を送る(失敗カードは確定処理を通らないため、内部の
  `session.text` ではなく textarea を読む)。校正は通さない。送信後も[再試行]は残す。textarea の入力に合わせて
  送信ボタンの有効・無効を更新する
- 結果が空のカード: `tryAdvanceQueue` で確定するテキストが空なら、校正を飛ばして `/api/finalize-session` を呼んだ後
  (サーバー側でコピー・履歴をしない)、カードを `sessionQueue` から外して画面から消し、Herdr 自動送信もしない。
  `notify_empty_result` がオンならトースト「認識結果がありませんでした」を出す。`failed` のカードには適用しない

### docs

`design.md` の該当箇所を新しい挙動に書き換える。対象は次のとおり。

- STT 送信の失敗時の扱い(254行付近「リトライなし」)
- SSE イベント一覧
- 設定項目
- 履歴の並び順
- `TranscriptionQueue` の記述

`docs/current/spec.md` にも、`on_flush` など古くなる箇所がある。grep で洗い出して更新する。

## 実装順序

0. Fraetor: 意図翻訳の削除(上記)。テストを通してコミット
1. fraetor-dictation: domain(設定モデル・イベント・ポート)→ `BatchWavSttEngine` とエンジン別の分類 → コーディネーター →
   `TranscriptionJobRunner` → `SegmentAccumulator` / `RecordingSessionService` → 公開口・docs。テストを各段で追加
2. fraetor-dictation のライブラリ側 E2E(`tests/e2e/test_real_audio.py`)を新しい契約に追従させ、ユーザー確認のうえ実行
3. コミット → タグ `v0.5.0` → push
4. Fraetor: `uv add` でタグを進める → 設定 → DI → HTTP → 確定処理 → 履歴 → 画面 → docs。テストを各段で追加
5. Fraetor の E2E 追加と、ユーザー確認のうえ実行(README の2コマンド分割、`AWS_PROFILE=sniper-fly` 明示)

## テスト

### fraetor-dictation (単体)

`_transcribe_sync` を差し替えた偽エンジンで検証する。

- 一時エラー1回 → 再送で成功し、`SegmentRetryingEvent(attempt=1)` の後に `RecognizedEvent` が来る
- 回数を使い切ると `TranscriptionStalledEvent` が来て `is_stalled`。以降の区間は送られない(A が止まると B は送信されない)
- 401 相当は再送せず即座に止まる。429・5xx・タイムアウト・通信エラーは再送する
- 待ち時間が `min(timeout, 上限の残り)` になり、上限の残りが次の待ち時間より短ければ打ち切る
- `resume()` で止まった区間から順に送り、区間順にテキストが来る。先頭区間の回数・上限がリセットされる
- `flush()` は送信中でも即座に返る。`stop()` は全区間の完了(または停止)まで待つ
- MAI / Gemini の `_classify_error` が SDK の例外を正しく分類する(実際の SDK 例外クラスを生成して渡す)
- コーディネーター: 送信が返らない状態でも `stop()` が即座に返る。最後の区間を `final=True` で切り出し、
  フックにセッションIDと区間番号が渡る
- ランナー: カード1が止まっている間にカード2が並列に完了する。止まったカードは確定フックを呼ばず `session_end {stalled: true}`。
  `retry` 成功で確定フックが呼ばれ `retried_manually: true`。実行中・未保持の `retry` は `False`。
  直近 N 件から外れた止まったジョブは捨てられて `retry_expired` が来る

### Fraetor

- `POST /api/sessions/{id}/retry` が受付可否を返す(ランナーは偽物)
- DI 配線: 設定の `stt.retry` が実際の送信の再送回数に効く(HTTP を偽サーバーで受けて、届いたリクエスト数で確認する。
  ライブラリ内部の属性は見ない)
- 意図翻訳の削除: 旧項目(`intent_translation_enabled` 等)が残った設定ファイルを読み込んでもエラーにならない
- `list_all` が保存順ではなく `started_at` の新しい順に返す
- E2E (`test_mai_transcribe.py` 系): `stt.mai.timeout_sec` を極小・`retry.max_retries=1` にした設定で録音 →
  `transcription_stalled` と `session_end {stalled: true}`、履歴とクリップボードに何も入らない →
  `/api/settings` でタイムアウトを戻して `/api/sessions/{id}/retry` → 実 MAI で文字起こしされ確定する
- `FinalizeSessionUseCase`: テキストが空ならコピーも履歴保存もしない
- E2E (`test_browser_ui.py`): 同じ手順をブラウザで行い、失敗表示・エラートースト(例外メッセージ入り)・[再試行]ボタン・
  成功後のテキストを確認する。手動再試行の成功後に Herdr 自動送信が走らないこと、失敗カードの送信ボタンが
  textarea の中身があるときだけ有効なことも確認する
- E2E (`test_browser_ui.py`): 無音の WAV で録音 → カードが消え、トーストが出て、履歴に残らず、クリップボードが変わらない。
  `notify_empty_result=false` ではトーストが出ない

## 検証手順(設計・統合レベル)

- 責務境界: リトライ・保持・再送の仕組みがライブラリ、再試行ボタン・保持件数の値・表示ラベル・成功後の Herdr の扱いが
  Fraetor にあること。Fraetor の本番コードが `dictation` を層ごとの公開口経由でだけ使っていること
  (import-linter が通ること、`from dictation import X` が `containers.py` とテスト以外に無いこと)
- `design.md` / `docs/current/spec.md` / `docs/boundary.md` の記述が実装と一致していること
- 実機確認: Wi-Fi を一時的に切る等で通信エラーを起こし、録音中に「再試行中」が出て回復後に文字が順番どおり出ること、
  停止・次の録音開始が待たされないこと、回数を使い切ったカードが後続カードの確定を止めないこと
- 統計タブ: 失敗した試行が失敗率に数えられ、成功した試行の応答時間だけが時間統計に入ること

## スコープ外

- ページ再読み込み時のカード復元と、複数ウィンドウでの確定処理の重複(docs/issues/0006)
- 最新以外のカードのコピー UX(0007)、カードの並べ替え・削除・書き置き(0008)
