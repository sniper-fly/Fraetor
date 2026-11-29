# 音声入力パイプラインの再設計(fraetor-dictation v0.6.0)と Fraetor 側の追従 実装プラン

## Context

v0.5.1 では、カード(1回の録音)の声と送信待ちリストがエンジンの中にあり、エンジンの持ち主が録音中は
コーディネーター、停止後はランナーと交代する。このため次の問題がある。

- 手動再試行が「止まったカードの元のエンジン」で送り直すため、遅い MAI で止まったカードを Gemini で救えない
- タイムアウトは試行ごと、リトライ設定は区間ごとに「その時点の設定」を読むため、送信中のカードに途中で変えた設定が効く
- 遅い通信を待たずにやめてやり直す手段(中止)が無い。持ち主が2人いるため、中止の届け先を状態で振り分ける必要が出る
- 画面の確定処理が録音順の直列のため、別のタブ宛てのカードまで前のカードのリトライを待つ

ライブラリを「カード単位の一方通行の流れ」に作り直し、ライブラリの役割を「声を区切って文字にし、区間ごとに順番に
知らせる。止まったカードは声だけを保持する」に絞る。

対話で確定した要点(変更しないこと):

| 論点 | 決定 |
|---|---|
| 設定の原則 | 自動で行う処理は録音開始時(カード作成時)の設定を使う。手動の再試行だけは押した時点の設定を使う。エンジンの選択・タイムアウト・リトライ・校正のオン/オフとタイムアウトのすべてに適用する |
| ユーザーの指示 | 終了(いつもの停止)と中止の2種類だけ。どちらも session_id でカードに届ける。録音中か停止後かで届け先を変えない |
| 終了 | 区切り係が残りを切り(声があれば積む)、文字起こし係は区間キューが空になるまでリトライ込みで送る |
| 中止 | 録音も止める。区切り係は終了と同じく残りを切る。文字起こし係は次の区間・次のリトライを読まずにやめ、応答待ちの通信は見捨てる(結果は捨てる)。送れていない区間はキューに残し、止まったカードになる |
| 再試行 | 止まったカードだけ受け付ける。押した時点の設定で STT クライアントを作り直し、残っている区間を先頭から送る(Gemini に切り替えていれば Gemini) |
| 止まった音声の保持 | ライブラリは保持数だけを受け取る(画面のカード数を知らない)。Fraetor は表示ブロック数とは別の設定「止まった音声の保持数」(既定5)で渡す。画面から消えたカードの音声を捨てる仕組みは docs/issues/0010 |
| 文字の記録 | ライブラリは持たない。`recognized`(session_id・区間番号・文字)を順に知らせるだけ。区間ごとの記録は Fraetor の区間の記録係が持ち、履歴の segments に使う |
| 削除するもの | ストリーミング型エンジンの口(`feed_audio` で全音声を流し込む形・`InterimEvent`・`SttCapabilities`)、`SegmentLifecycleHookPort`(利用者なし。付加情報の口は docs/issues/0011)、記録係(`SegmentAccumulator`)、中継係(`SttEventRelay`)、`TranscriptionJobRunner`、`TranscriptionJob`、`SttEnginePort`、`BatchWavSttEngine`、`create_stt_engine` |
| 残すもの | `RecognizedTextTransformPort`(認識結果を流す前の変換)、結果キュー(将来の重い変換で送信を止めないため)、`SttLatencyHookPort`、`SessionFinalizationHookPort`(基本情報だけを渡す)、拡声器(`EventBroadcasterPort` / `SSEBroadcaster`) |
| Fraetor の確定の順番 | 送信先のタブ(録音開始時の `targetPaneId`)ごとに直列、タブが違えば待たない。Herdr に送らないカードは「クリップボード」という1つの宛先として直列。クリップボードには最後に確定したカードの文章が残る(了承済み) |

fraetor-dictation は Fraetor 以外のホスト(Tanakahn 等)とも共有している。v0.6.0 は公開 API の非互換変更を含むため
マイナーを上げる。他のホストはタグ指定で依存しており、v0.6.0 に上げるまで影響は無い。

## 設計: fraetor-dictation v0.6.0

### 係と持ち物

| 係 | クラス(新設・置き換え) | 仕事 |
|---|---|---|
| 録音サービス(窓口) | `RecordingSessionService`(変更) | HTTP からの開始・終了・中止・再試行を受ける。開始ならカードを作って台帳に登録しマイクをつなぐ。それ以外は台帳でカードを引いて呼ぶ。録音中のカードへの終了・中止はマイクを外してから呼ぶ。最大長・無音での自動終了(`SessionTimeoutMonitor`) |
| カード台帳 | `CardRegistry`(新設) | 登録・session_id で引く・外す。shutdown 時に動いているカードを待つ。判断はしない |
| 止まったカードの保持係 | `StalledCardRetention`(新設) | 止まったカードを止まった順に直近 `retained_count_fn()` 枚だけ残す。外したカードは声を捨て、台帳から外し、`retry_expired` を配信する |
| カード | `Card`(新設) | 1回の録音。区切り係・区間キュー・文字起こし係・結果キュー・受け取り係・設定の写しを束ね、`finish()` / `cancel()` / `retry(config)` と状態を持つ |
| 区切り係 | `SegmentCutter`(`AudioPipelineCoordinator` を置き換え) | マイクの PCM を受けてバッファし、VAD で発話を追い、無音区切りで「声のある区間」だけを WAV にして区間キューに積む。前方の無音を削る `trim_before_sample` の扱いは今のエンジンから移す |
| 区間キュー | `ChunkQueue`(新設) | 区間(`Chunk`)の行列。成功した区間だけを先頭から取り除く。閉じたら(終了)新しい区間は来ない |
| 文字起こし係 | `Transcriber`(新設。今の `BatchWavSttEngine` の送信・リトライを移す) | 区間キューの先頭を1件ずつ STT クライアントで文字にする。リトライの判定は v0.5.1 と同じ(対象・間隔 2×2^n・`min(タイムアウト, 上限の残り)`)。値は設定の写しから読む |
| STT クライアント | `SttClientPort`(新設)、`MaiTranscribeClient` / `GeminiTranscribeClient`(縮小) | WAV を1回送って文字を返す(`transcribe`、別スレッドで呼ばれる)と、例外の分類(`classify_error`)だけ |
| 結果キュー・受け取り係 | `Card` 内部の `asyncio.Queue` と受け取りタスク | 文字起こし係の結果(文字・再試行中・止まった)を受け、文字は `RecognizedTextTransformPort` を通してから拡声器へ。受け取り側の例外は受け止めて送信に影響させない |

### カードの状態

`RECORDING` → (終了) → `TRANSCRIBING` → `DONE`、または `TRANSCRIBING` → (リトライを使い切る) → `STALLED`。
`RECORDING` / `TRANSCRIBING` → (中止) → `STALLED`。`STALLED` → (再試行) → `TRANSCRIBING`。
`STALLED` → (保持係が外す) → 破棄。`DONE` になったカードは台帳から外す。

- `finish()`: `RECORDING` のときだけ受ける。区切り係に最後の切り出しをさせ、区間キューを閉じ、`processing` を配信し、
  文字起こし係が空にするのを待つ
- `cancel()`: `RECORDING` / `TRANSCRIBING` のときだけ受ける(戻り値 bool)。`RECORDING` なら区切り係に最後の切り出しを
  させてキューを閉じる。文字起こし係のタスクをキャンセルする(応答待ちの `wait_for` でもリトライ待ちの `sleep` でも止まる)。
  `TranscriptionStalledEvent(error_kind="cancelled")` を出して `STALLED` にする
- `retry(config)`: `STALLED` のときだけ受ける(戻り値 bool)。設定の写しを `config` に差し替え、新しい文字起こし係で
  先頭の区間から送る。`processing` を配信する
- 成功(`DONE`): 確定フック(`SessionFinalizationHookPort.on_session_finalized`)に基本情報を渡し、
  `session_end {stalled: false, retried_manually}` を配信
- 止まった(`STALLED`): `session_end {stalled: true}` を配信し、保持係に知らせる

### 設定の写し

- 新設 `TranscriberConfig`(BaseModel, arbitrary types): `client: SttClientPort`、`timeout_sec: float`、`retry: SttRetryPolicy`
- ホストは `transcriber_config_fn: Callable[[], TranscriberConfig]` を録音サービスに渡す。カード作成時と再試行時に1回ずつ呼ぶ
  (呼んだ時点の設定でエンジンを選び、クライアントを作る)。カードの途中では呼ばない
- `SttEngineSpecPort.create(credentials, *, sample_rate, settings) -> SttClientPort`(設定は値で受ける。
  `settings_fn` / `retry_policy_fn` / `latency_hook` の引数は外す。応答時間フックは文字起こし係が持つ)
- 区切り係が使う無音区切り・VAD・録音の最大長・無音で終了するまでの時間は、今と同じく録音開始時に `Callable` から読む

### ドメインモデル・イベント

- `RecordingSession` は `id`・`started_at`・`target_pane_id` だけにする(`segments` と `full_text` を外す)。確定フックはこれを渡す
- `Chunk`(BaseModel): `chunk_index: int`、`wav: bytes`、`phase: Literal["flush", "stop"]`
- `RecognizedEvent(text, chunk_index)`、`SegmentRetryingEvent`(v0.5.1 と同じ項目)、
  `TranscriptionStalledEvent(chunk_index, error_kind, status_code, message)`。`error_kind` に `"cancelled"` を加える
- `InterimEvent` を削除

### SSE

| イベント | 中身 | v0.5.1 との差 |
|---|---|---|
| `status` | 開始 `{recording: true, session_id, target_pane_id, target_pane_label, herdr_requested}`、停止 `{recording: false, session_id, herdr_send_confirmed}` | 同じ。中止で録音が止まったときも停止の `status` を出す |
| `recognized` | `{session_id, chunk_index, text}` | `segment_id` を `chunk_index` に置き換え |
| `processing` / `processing_done` | `{session_id, message}` / `{session_id}` | 終了後と再試行の開始時に出す(`capabilities` による分岐は無くす) |
| `segment_retrying` / `transcription_stalled` | v0.5.1 と同じ。中止は `transcription_stalled {error_kind: "cancelled", message: "cancelled"}` | `error_kind` に `cancelled` |
| `session_end` | `{session_id, stalled: true}` / `{session_id, stalled: false, retried_manually}` | 同じ |
| `retry_expired` | `{session_id}` | 同じ |
| `error` | 開始失敗 `{message}` | 同じ |

### 公開口

- 加える: `Card` は公開しない(録音サービス経由で使う)。`SttClientPort`、`TranscriberConfig`、`Chunk` を加える
- 外す: `SttEnginePort`、`SttCapabilities`、`InterimEvent`、`SegmentLifecycleHookPort`、`SegmentAccumulator`、`SttEventRelay`、
  `TranscriptionJobRunner`、`TranscriptionJob`、`AudioPipelineCoordinator`、`create_stt_engine`
- `RecordingSessionService` の生成引数: `app_state`、`audio_capture`、`vad_factory`、`broadcaster`、`finalization_hook`、
  `transcriber_config_fn`、`retained_count_fn`、`segment_silence_sec_fn`、`max_session_duration_sec_fn`、`silence_timeout_sec_fn`、
  任意で `text_transform`・`latency_hook`。台帳・保持係・カードの組み立ては録音サービスの内側で行う
- 公開メソッド: `start_session(...)`、`stop_session(...)`(終了)、`cancel_session(session_id) -> bool`、
  `retry_session(session_id) -> bool`、`shutdown(timeout)`

### docs

- `docs/boundary.md`: 「区間の直列送信・リトライ・止まった音声の保持・中止はライブラリ、区間ごとの文字の記録・履歴・
  保持数の値・表示はホスト」を実例に追記。ストリーミング型の記述と `SegmentLifecycleHookPort` の記述を外す
- README の公開 API の説明を新しい構成に合わせる

## 設計: Fraetor

### 設定

- `DynamicSettings.stalled_audio_retention_count: int = Field(default=5, ge=0)` を追加。設定画面に
  「止まった音声の保持数」(件)。注記「画面の表示ブロック数とは別。止まったカードの音声を、再試行のために何枚まで残すか」
- `SttSettings.retry` は v0.5.1 のまま

### DI (`src/containers.py`)

- `transcriber_config_fn`: 呼ばれた時点の `settings.stt` から、選択中エンジンの `STT_ENGINE_SPECS[engine].create(...)`
  でクライアントを作り、`timeout_sec` と `retry` を詰めた `TranscriberConfig` を返す
- `retained_count_fn`: `stalled_audio_retention_count`
- `RecordingSessionService` に上記と `finalization_hook`(`DictationSessionFinalizationAdapter`)・`latency_hook` を渡す。
  `TranscriptionJobRunner`・`SegmentAccumulator`・`SttEventRelay`・`AudioPipelineCoordinator` のプロバイダを消す

### HTTP

- `POST /api/sessions/{session_id}/cancel` → `recording_session_service.cancel_session(id)` → `{"accepted": bool}`
- `POST /api/sessions/{session_id}/retry` は呼び先を `retry_session` に変える
- `POST /api/proofread` は任意の `timeout_sec` を受け、指定があればそれを使う(`ProofreadTextUseCase.execute(text, *, timeout_sec=None)`)

### 区間の記録係

- 新設 `SegmentRecorder`(`src/transcript_history/application/`): 拡声器を購読するバックグラウンドタスクで `recognized` を受け、
  session_id ごとに `{chunk_index: text}` を持つ。`retry_expired` で捨てる。保持は直近 100 セッションまで(古いものから捨てる)
- `FinalizedSession.segments` は、確定時に `SegmentRecorder` から区間番号順に取り出して作る(取り出したら捨てる)
- `FinalizedSession.from_recording` はライブラリの `RecordingSession`(segments なし)と記録係の区間から作る
- 履歴(`history.jsonl`)の `segments` 欄は今の形のまま保存する

### 画面 (`src/templates/index.html`)

- 確定の順番: 「確定中」の印を宛先キーごとに持つ。宛先キーは `herdrRequested ? (targetPaneId ?? '__clipboard__') : '__clipboard__'`。
  `tryAdvanceQueue` は宛先キーごとに「まだ確定しておらず失敗もしていない一番古いカード」を確定する
- 校正の写し: `status {recording: true}` でカードを作るとき、`proofreadEnabled`(localStorage のトグル)と
  `proofreadTimeoutSec`(読み込み済み設定の `proofread_timeout_sec`)をカードに記録する。確定時はカードの値を使い、
  `/api/proofread` に `timeout_sec` を渡す。手動再試行のカードは、再試行を押した時点の値に写し直す
- 中止: 録音中・文字起こし中・再試行中のカードに[中止]ボタン。`POST /api/sessions/{id}/cancel`。
  `transcription_stalled {error_kind: "cancelled"}` はカードに「中止しました」と表示し、エラートーストは出さない
- `recognized` は `chunk_index` を使う(表示は今どおり末尾に足す)
- 理由の表示に `cancelled` →「中止」を加える

### docs

`design.md` の該当箇所(STT 送信の構成、SSE、設定、確定の順番、校正、履歴の segments、中止)と、
`docs/issues/0006`・`0010`・`0011` の関連記述を新しい構成に合わせる。

## 実装順序

1. Fraetor: issue 0010・0011 と CLAUDE.md の変更を main に入れる
2. fraetor-dictation(ブランチ `feat/v060-card-pipeline`): ドメイン(モデル・イベント・`SttClientPort`・`TranscriberConfig`)→
   STT クライアントの縮小と spec → `ChunkQueue`・`SegmentCutter`・`Transcriber` → `Card`・`CardRegistry`・`StalledCardRetention` →
   `RecordingSessionService` → 旧部品の削除・公開口 → E2E のハーネス(`tests/e2e/conftest.py`)と examples → docs。各段でテスト
3. ライブラリ E2E を実行 → 1コミットにまとめて main へ → タグ `v0.6.0` → push
4. Fraetor(ブランチを切る): `uv add` で v0.6.0 → 設定・DI・HTTP・校正 API → 区間の記録係・履歴 → 画面 → design.md。各段でテスト
5. Fraetor E2E を実行 → main へマージして push

## テスト

### fraetor-dictation(単体)

- 文字起こし係: v0.5.1 のリトライ系テスト(再送成功・使い切り・4xx 即停止・待ち時間と上限)を移す。
  設定の写しを途中で差し替えても、動いている文字起こし係の値は変わらない
- カード: 終了で全区間を送って `DONE`・確定フックに基本情報。中止は録音中・応答待ち中・リトライ待ち中のいずれでも
  すぐ `STALLED` になり、応答待ちだった区間がキューに残る。中止後に届いた遅い応答は捨てられる。
  再試行は `STALLED` のときだけ受け、別の `TranscriberConfig`(別クライアント)で残りの区間を先頭から送る。
  二重の再試行・確定後の中止は受け付けない
- 区切り係: 無音のみの区間は積まない。`trim_before_sample` の扱い(v0.5.1 のテストを移す)。終了・中止とも最後の区間を切る
- 保持係: 止まった順に直近 N 枚だけ残り、外したものは `retry_expired`。N を減らすと次の判定で切り詰める
- 録音サービス: カードごとに `transcriber_config_fn` が開始時に1回だけ呼ばれる(途中で設定を変えても既存カードに効かない)。
  録音中のカードへの中止でマイクが外れ、停止の `status` が出る。カード同士が独立に完了する
- 結果の受け取り係: 変換フックが遅くても次の区間の送信は待たない。変換フックの例外で送信が止まらない
- MAI / Gemini の `classify_error`(v0.5.1 のテストを移す)

### Fraetor

- DI: 録音中に設定のエンジンを切り替えて次の録音を始めると、古いカードは元のエンジン、新しいカードは新しいエンジン
  (偽サーバーに届いたリクエストで確認)。止まったカードの再試行は押した時点のエンジン
- `POST /api/sessions/{id}/cancel` の受付可否、`/api/proofread` の `timeout_sec`
- 区間の記録係: `recognized` を区間番号順に記録し、確定時に segments になる。`retry_expired` と上限で捨てる
- 設定: `stalled_audio_retention_count` の既定値と、旧設定ファイルの読み込み
- E2E(ブラウザ、SSE と API を Playwright で横取り): タブA宛てのカード1がリトライ中でもタブB宛てのカード2は先に
  Herdr へ送られる。同じタブA宛てのカード3はカード1を待つ。宛先の無いカードは録音順。中止で「中止しました」と[再試行]、
  エラートーストは出ない。録音後に校正をオフにしても、そのカードは録音開始時の設定で校正される
- E2E(実 MAI / Vertex): 録音中に中止 → 止まったカード → 設定を Gemini に切り替えて再試行 → Gemini で確定。
  v0.5.1 の「止まる → 再試行」E2E を新しい構成に追従させる

## 検証手順(設計・統合レベル)

- 責務境界: 声の区切り・送信・リトライ・中止・止まった声の保持はライブラリ、区間ごとの文字の記録・履歴・
  保持数の値・確定の順番・校正・表示は Fraetor。ライブラリが画面のカード数や Fraetor 固有の型を知らないこと
  (import-linter・`lint-imports`)
- 設定の原則: どの設定もカード作成時に写し取られ、手動再試行で写し直されること(エンジン・タイムアウト・リトライ・校正)
- `docs/boundary.md`・`design.md`・README が実装と一致していること
- 実機: MAI が遅いときに中止 → Gemini に切り替えて再試行で救えること。別タブ宛てのカードが待たされないこと

## スコープ外

- 画面から消えた止まったカードの音声を捨てる仕組み(0010)
- 区間ごとの付加情報(VS Code の選択範囲など)の口(0011)
- 複数ウィンドウでの確定の重複とリロード時の復元(0006)
- ストリーミング型の STT エンジン
