# Voice Input App - 要件定義 v5

## 概要

Linux / macOS 上で動作する音声入力アプリ。HTTP API で録音を開始/停止し、MAI Transcribe でバッチ認識、認識結果をブラウザにリアルタイム表示する。録音停止後、LLM による自動校正を経てテキストを編集、クリップボードにコピーする。

## アーキテクチャ

```
HTTP API (POST /api/toggle-recording) <-- DE キーバインド (curl)
         |
         v
  Python常駐プロセス (FastAPI)
         |
         v
    MAI Transcribe
    (認識)
         |
         v
SSE -> ブラウザ (TailwindCSS)
    |    |- メインタブ: 現在のセッション表示
    |    |- 履歴タブ: 過去セッション一覧
    |    +- 統計タブ: STTの応答時間 (エンジン別)
    |
録音停止後
    |
    v
POST /api/proofread (校正ON時)
    |    Vertex AI Gemini で自動校正
    |    (誤字脱字・句読点・フィラーワード修正)
    v
pyperclip でクリップボードにコピー
```

## 録音トグル

- `POST /api/toggle-recording` で録音開始/停止をトグル
- デスクトップ環境のキーバインド機能で任意のキーに `curl -X POST http://127.0.0.1:8765/api/toggle-recording` を割り当て
- Wayland / X11 どちらでもDEネイティブのキーバインドで動作

## 機能要件

| # | 要件 |
|---|------|
| 1 | Python 常駐プロセス (FastAPI) が HTTP API (`POST /api/toggle-recording`) で録音トグルを受け付け |
| 2 | トグル操作 → MAI Transcribe 接続 → マイクキャプチャ開始 |
| 3 | 録音停止時に MAI Transcribe でバッチ認識 → SSE でブラウザに表示 |
| 4 | MAI Transcribe の recognized → そのまま確定テキストとして SSE でブラウザに表示（緑） |
| 5 | 再トグル → 録音停止、STT キューの残りイベントを処理 |
| 6 | 録音停止 → 校正ON時は LLM で自動校正 → textarea で確定テキストを編集 → クリップボードにコピー + JSONL に保存 |
| 7 | セッション終了後 → セッション結果を JSONL に保存 |
| 8 | **最大セッション時間: 10分**（定数で設定可能）。超過時は自動で録音停止 |
| 9 | ブラウザ GUI は通常タブとして開き、ユーザーが手動配置 |
| 10 | 履歴タブから個別セッションを削除可能 (`DELETE /api/history/{session_id}`) |
| 11 | 録音停止時に LLM (Vertex AI Gemini) でテキスト自動校正。デフォルトON、ブラウザUIでON/OFF切替可能 |
| 12 | 校正は誤字脱字・余計な句読点・フィラーワードを修正し、原文の意味を変えない |
| 13 | 発話終了から2分間無音が続いたら自動で録音停止 (Silero VAD でローカル検出) |
| 14 | 無音が3秒続いたら、そこまでの発話区間を1セグメントとして逐次文字起こしに送る (録音中にテキストが順次確定していく) |
| 15 | 一部の設定値はプロセス再起動なしにブラウザの設定タブから変更できる (「動的設定」章参照) |
| 16 | `POST /api/toggle-recording-and-send-to-herdr` で、録音開始時に前面のHerdrペインを自動記録し、録音停止時にそのセッションを送信確定としてマークする。校正完了後、確定済みのセッションはHerdrの対象ペインへ自動送信される (「Herdr連携によるコピペ不要送信」章参照) |
| 17 | STT 送信の一時的な失敗は自動で再送する。自動再送を打ち切ったカードと [中止] したカードは確定せず、[再試行] ボタンで止まった区間から、押した時点の設定 (エンジン含む) で送り直せる。認識結果が空のカードは消す (「STT 送信の失敗とリトライ」章参照) |

## ブラウザ UI

### メインタブ (ブロック表示モード)

```
┌─ Voice Input ──────────────────────────────────┐
│ [メイン] [履歴] [設定] [統計]                      │
│                                                  │
│ ┌──────────────────────────────────────────────┐ │
│ │          録音: ● 停止中  校正: [ON]              │ │
│ └──────────────────────────────────────────────┘ │
│                                                  │
│ ┌─ ブロック (最新・上) ────────────────────────┐  │
│ │ <textarea> 確定テキスト (編集可能)             │  │
│ │ それから...                          [認識中]  │  │
│ │ 送信先: [🔽 w1:p1 (claude-code) ▼]  [送信]     │  │
│ └────────────────────────────────────────────────┘  │
│ ┌─ ブロック (1つ古い) ─────────────────────────┐  │
│ │ ...                                             │  │
│ └────────────────────────────────────────────────┘  │
│  (`herdr_slot_count`件まで、新しいものが上)        │
└──────────────────────────────────────────────────┘
```

- `#blocks-container` に、直近の未表示上限 (`herdr_slot_count`、既定4件) までの
  セッションをブロックとして同時表示する (新しいものが上)。表示件数を超えた
  古いブロックは、確定済みのものから順に表示対象から外れる (「Herdr連携に
  よるコピペ不要送信」章参照)
- 各ブロックは自分専用の `<textarea>` + 処理中表示 (`block-interim-{id}`。
  「文字起こし中...」「校正中...」) + Herdr送信先選択ドロップダウン +
  個別送信ボタン + [中止]・[再試行] ボタンを持つ。ブロック間でテキスト・送信先が
  混線しないよう、DOM要素・状態 (`sessionQueue` の各アイテム) ともに
  セッションIDごとに独立させている
- `<textarea>` は自由にカーソル移動・編集可能。他のブロックの状態変化
  (新規セッション開始・確定・退避) によって、既存ブロックの `<textarea>`
  の内容が書き換えられることはない (「複数ブロック表示のDOM管理」章参照)
- SSE `recognized` イベント受信時: `session_id` が指すブロックの `<textarea>`
  末尾にのみ追加表示 (カーソル位置を保持)。1セッションの録音中に無音区切り
  ごとに複数回届く (「逐次文字起こし (無音区切り)」章参照)
- SSE `session_end` 受信時: 該当セッションを完了済みにする。同じ宛先 (送信先の
  タブ。Herdr に送らないカードは「クリップボード」) の中で最も古い未確定セッション
  が完了していれば、そのカードの校正の写しが ON なら `POST /api/proofread`
  で校正後、`POST /api/finalize-session` で送信し確定する。確定後もブロックは
  DOM上に残り続け、テキストが消えることはない (詳細は「セッション管理」章参照)
- ブロックの送信ボタンは、そのセッションが確定するまで無効化される。
  ただし送信が止まったブロック (`failed`) は、textarea が空でない間だけ有効
- ブロックの textarea の下に状態表示欄 (`block-status-{id}`) を持つ。処理中
  表示は `processing_done` で消えるため、リトライ中・失敗・中止・保持期限切れの
  表示はここに分けて出す (「STT 送信の失敗とリトライ」章参照)
- [中止] は録音中・文字起こし中・再試行中のブロックにだけ出す
  (「STT 送信の失敗とリトライ」章の「中止」参照)

### 履歴タブ

```
┌─ Voice Input ──────────────────────────────────┐
│ [メイン] [履歴]                                   │
│                                                  │
│ ┌─ 2026-04-04 14:32 ──────────────── [削除] ─┐  │
│ │ 明日の会議の資料を準備しておいてください。     │  │
│ │ よろしくお願いします。                        │  │
│ └────────────────────────────────────────────┘  │
│ ┌─ 2026-04-04 14:28 ──────────────── [削除] ─┐  │
│ │ 了解です                                     │  │
│ └────────────────────────────────────────────┘  │
│                                                  │
└──────────────────────────────────────────────────┘
```

- 履歴は JSONL ファイルから読み込み
- 録音開始時刻 (`started_at`) の新しい順に表示する。ファイルへは確定順に
  追記するため、手動再試行で後から確定したカードも録音した時刻の位置に出る
  (並べ替えは `JsonlHistoryRepository.list_all` が行う)
- 各履歴カードの右上に「削除」ボタン。クリックで即削除（確認なし）
- 削除後は一覧を再取得して再描画

### 設定タブ

```
┌─ Voice Input ──────────────────────────────────┐
│ [メイン] [履歴] [設定] [統計]                      │
│                                                  │
│ ┌────────────────────────────────────────────┐  │
│ │ 最大セッション時間            [   600 ] 秒  │  │
│ │ 無音セッション終了            [   120 ] 秒  │  │
│ │ 無音区切り (逐次文字起こし)   [   3.0 ] 秒  │  │
│ │ 発話判定の閾値                [   0.5 ] 0〜1│  │
│ │ ...                                          │  │
│ └────────────────────────────────────────────┘  │
│ [保存]  保存しました (次回の録音から反映されます)   │
└──────────────────────────────────────────────────┘
```

- タブ表示時に `GET /api/settings` で現在値を読み、入力欄を生成する
- 入力欄の一覧はJS側の `SETTINGS_FIELDS` (項目名・ラベル・単位・step) が
  唯一の定義元。`DynamicSettings` との項目一致は
  `tests/presentation/routes/test_page_routes.py` で検証する
  (片方だけ増減すると、欠落項目が既定値へ静かに戻るため)
- 「保存」で全項目を `PUT /api/settings` に送る。部分更新ではない
- STT の項目は汎用の `SETTINGS_FIELDS` ではなく、「認識エンジン」の選択と、
  選択中エンジンの入力欄に分けて出す。入力欄は `GET /api/settings/stt-schema`
  (ライブラリのエンジン設定モデルの JSON Schema: 型・範囲・選択肢) から組み立て、
  ラベル・単位・選択肢の表示名だけ JS 側の `STT_FIELD_LABELS` が持つ。
  エンジンが増えても画面側の変更は表示名だけで済む
- STT のリトライ設定 (`stt.retry`、エンジン共通) は JS 側の `STT_RETRY_FIELDS`
  が入力欄を持つ: 「自動リトライ回数」(回) と「1区間の文字起こし上限時間
  (リトライ込み)」(秒)。後者には「各送信はタイムアウトとこの上限の短い方で
  打ち切ります」と注記し、選択中エンジンの `timeout_sec` より短いときだけ黄色の
  警告を出す (保存は止めない)。項目がライブラリの `SttRetryPolicy` と一致する
  ことは `test_page_routes.py` で検証する
- 「止まった音声の保持数」(`stalled_audio_retention_count`、件) に「画面の表示
  ブロック数とは別。止まったカードの音声を、再試行のために何枚まで残すか」と注記する
- 効果音は `sound_enabled` (チェックボックス) と `sound_volume` で調整する
- 「認識結果が空のとき通知する」(`notify_empty_result`、チェックボックス) で、
  空のカードを消したときのトーストを切り替える
- 422 のバリデーションエラーは FastAPI の `detail` を整形してその場に表示する

## セッション管理

| 項目 | 仕様 |
|------|------|
| セッション開始 | `POST /api/toggle-recording` (または `POST /api/toggle-recording-and-send-to-herdr`) → ライブラリの録音サービスがカードを作り (このとき `transcriber_config_fn` で STT の設定の写しを取る) → マイクキャプチャ開始。SSE `status(recording=true, session_id, target_pane_id, herdr_requested)` でブラウザにセッションを登録し、新しいブロックとして即座に表示に追加する。ブラウザはこのとき校正のオン/オフとタイムアウトをブロックに写し取る |
| セッション終了 (録音停止) | 再トグル、セッション時間上限 (10分) 到達、または発話終了から2分間の無音。`RecordingSessionService.stop_session()` は文字起こしの完了を待たずに即座に返る。SSE `status(recording=false, session_id, herdr_send_confirmed)` を送信する |
| 中止 | `POST /api/sessions/{session_id}/cancel`。録音中のカードなら録音も止め (停止の `status` を出す)、送信中のカードなら応答待ちの通信を見捨てる。どちらも送れていない区間を残した「止まったカード」になる (「STT 送信の失敗とリトライ」章参照) |
| 文字起こし処理 | カードごとの文字起こし係 (ライブラリ) が録音中から区間を順に送り、カード同士は並列に処理される (詳細は「文字起こしランナー」章参照)。処理中でも次のセッションをすぐに開始できる |
| ブラウザ表示 (セッション分離) | すべてのSSEイベントに `session_id` が乗る。ブラウザは `session_id` ごとに独立した状態を持つ表示キュー (`sessionQueue`) を持ち、直近 `herdr_slot_count` 件をブロックとして同時表示する。他セッションの `recognized` 結果は該当セッションのブロックにのみ反映される (詳細は「文字起こしランナー」「Herdr連携によるコピペ不要送信」章参照) |
| 自動確定フロー | 確定の順番は**宛先キーごとに直列**。宛先キーは `herdrRequested ? (targetPaneId ?? '__clipboard__') : '__clipboard__'` (録音開始時の送信先のタブ。Herdr に送らないカードはまとめて「クリップボード」)。`tryAdvanceQueue` は宛先キーごとに、`sessionQueue` 中で最も古い未確定・未失敗のセッションが `session_end` を受信済みなら、そのカードの校正の写しが ON なら写したタイムアウトで校正後に `POST /api/finalize-session` (session_id指定) で確定 → そのブロックを確定済みにする (DOM上には残る) → 同じ宛先の次のセッションが既に完了済みなら即座に連続して確定する。「確定中」の印 (`finalizingKeys`) も宛先キーごとに持つので、別のタブ宛てのカードは前のカードのリトライを待たない。同じ宛先の中では**録音順に1件ずつ**確定し、ユーザーの手動操作は不要。クリップボードには最後に確定したカードの文章が残る。送信が止まったセッション (`failed`) は飛ばして後ろを確定する。確定済みまたは失敗中で、表示件数の上限を超えたブロックのみ表示から外れる |
| 空の結果 | 全区間の送信に成功してテキストが空 (空白のみ含む) なら、校正を飛ばして `finalize-session` を呼んだ後 (サーバーはコピー・履歴保存をしない)、ブロックを消す。Herdr にも送らない。`notify_empty_result` がオンならトースト「認識結果がありませんでした」を出す。止まったブロックは空でも消さない |
| クリップボード | メイン画面のコピーボタンは最新のブロックの内容をコピーする。履歴カードのコピーはそのカード自身の内容のみをコピーする (他セッションの内容と混在しない) |
| 履歴保存 | 文字起こし完了時ではなく、確定 (`finalize-session`) 時に JSONL に追記。各エントリは対応する1セッションの内容のみを含み、他セッションと混在しない。確定するテキストが空ならコピーも保存もしない (`FinalizeSessionUseCase`) |
| 履歴削除 | `DELETE /api/history/{session_id}` で個別削除 |

## 音声キャプチャ (プラットフォーム別ライフサイクル戦略)

`AudioCapturePort` (`dictation/domain/ports.py`) がドメイン層のポートを定義し、
`SounddeviceCaptureBase` (`dictation/infrastructure/audio/sounddevice_base.py`)
が sounddevice 依存の共通実装 (PCM 取得: 16kHz/16-bit/mono、コールバック→
シンク書き込み) を提供する。ストリームのライフサイクル戦略だけを実装ごとに
分ける。`create_audio_capture()`
(`dictation/infrastructure/audio/factory.py`) がプラットフォームを判定して
実装を選択し、DIコンテナ (`containers.py`) が `RecordingSessionService` に
注入する。プラットフォーム分岐はファクトリの1箇所のみ。

| 実装 | 対象 | 戦略 |
|------|------|------|
| `PersistentStreamCapture` | macOS | ストリームを初回録音時に一度だけ開き、プロセス終了まで閉じない。録音 ON/OFF はシンク差し替えのみ |
| `PerSessionStreamCapture` | Linux (その他) | セッションごとにストリームを開閉し、録音中のみマイクを掴む |

- macOS で常駐方式を採る理由: PortAudio (CoreAudio バックエンド, v19.7.0 時点)
  には `stream.stop()/close()` が CoreAudio IO スレッドのリスナー発火と重なると
  ABBA デッドロックしてプロセス全体が固まる既知のバグがあるため、
  stop/close をそもそも呼ばない
- macOS のトレードオフ: 初回録音以降、マイクは常時オープン
  (マイク使用中インジケータが点灯し続ける)
- ストリームの open/stop/close はブロックし得る同期呼び出しのため、
  どの実装も `asyncio.to_thread` でイベントループから隔離する
- コールバック内で sink が例外を投げると PortAudio はストリームを無音で
  abort し、以後何も通知しない。原因調査のため共通実装
  (`sounddevice_base.py`) で必ずログに残してから再 raise する
- `PersistentStreamCapture` は CoreAudio 側の要因 (省電力・デバイス切断等)
  で無音 abort された場合に自己修復する: `start_recording` の度に
  `stream.active` を確認し、非アクティブなら (close()/stop() は呼ばずに、
  デッドロックバグを踏まないよう参照を捨てるだけで) 再オープンする

## 発話区間検出 (VAD)

`SpeechActivityDetectorPort` (`dictation/domain/ports.py`) がポートを定義し、
`SileroSpeechActivityDetector`
(`dictation/infrastructure/vad/silero_vad_detector.py`) が Silero VAD を使い、
発話終了からの無音タイムアウトを検出する。カードごとの区切り係
`SegmentCutter` (`dictation/application/segment_cutter.py`) が `AudioCapturePort`
のシンクとして PCM を受け、自分のバッファに足しつつ VAD (`feed`) に流す。

- Silero VAD は 512サンプル (16kHz時) 固定のウィンドウしか受け付けないため、
  `SpeechActivityDetector` 内部でバッファリングし、512サンプル単位に
  区切って推論する
- VAD推論はオーディオコールバックスレッド内で同期実行する。1ウィンドウ
  (32ms分) あたりの推論は1ms未満であり、PCM のバッファ追記と同程度に
  軽いため、別スレッド/非同期化は行わない
- VAD推論の例外はログに記録して握り潰し、録音・STTには伝播させない
- 無音タイムアウト用の `last_speech_time` (`time.monotonic()` 基準) に加え、
  `last_speech_start_sample` (直近に検出した発話開始位置) を公開する。
  `VADIterator` が発話開始時に返す `start` (= `speech_pad_ms` 分さかのぼった
  累積サンプル位置) をそのまま保持し、新しい発話を検出するたびに上書きする。
  基準はこのVADインスタンスに投入した累積サンプル数で、STTへ渡すPCMと
  同一ストリームなので、`* 2` (16bit) でそのままバッファのバイトオフセット
  に換算できる。発話未検出時は `None`。この値は「直近の発話開始位置」
  であり「未送信区間の先頭」ではない点に注意 (詳細は「逐次文字起こし」章)
- モデルは JIT 形式 (`load_silero_vad()` デフォルト、torch 経由) を使用。
  torch は CPU 専用ビルドを `pyproject.toml` の `[tool.uv.sources]` /
  `[[tool.uv.index]]` で固定し、GPU 関連の巨大な依存を回避している

## 逐次文字起こし (無音区切り)

録音中に無音が `segment_silence_sec` 秒 (既定3秒) 続いた時点で、そこまでの
発話区間を1区間として送信する。セッション全体を停止時に1回送る方式に
比べ、確定までのリードタイムがセッション長に比例して伸びなくなり、無音区間を
送らない分だけデータ量も減る。トレードオフとしてAPIリクエスト回数は増える。

仕組みはすべてライブラリ (fraetor-dictation v0.6.0) が持ち、Fraetor は
`segment_silence_sec` の値を `Callable` で渡すだけ (録音開始時に1回読む)。
カード (1回の録音) は次の係を束ねた一方通行の流れになっている。

```
マイク -> 区切り係 (SegmentCutter) -> 区間キュー (ChunkQueue)
       -> 文字起こし係 (Transcriber, STT クライアントで1件ずつ送る)
       -> 結果キュー -> 受け取り係 (RecognizedTextTransformPort -> 拡声器へ)
```

- **区切り係 `SegmentCutter`**: カードごとにセッション全体の PCM をバッファし、
  `SegmentSilenceMonitor` (「残り時間だけ `asyncio.sleep` して起きる」方式) の
  発火のたびに、前回の切り出し以降で最初の発話開始位置から末尾までを WAV の
  区間 (`Chunk`: `chunk_index`・`wav`・`phase`) にして区間キューに積む。前回の
  切り出し以降に新しい発話が無ければ切り出さない (無音の PCM は増え続けるため、
  「新しいバイトがあるか」では無音のみの区間を送ってしまう。実際にこの判定が
  漏れて無音中も API 呼び出しが続く不具合があった)
- **前方無音の削除**: VAD の `last_speech_start_sample` は「直近に検出した
  発話の開始位置」を常に上書きする値であり、「まだ切り出していない発話区間の
  先頭」ではない。VAD の値をそのまま使うと、1区間に複数の発話が含まれるとき
  最後の発話より前が削られる (実際に発生した不具合: 無音区切りの直後に次の発話を
  始めると前半が消える)。このため区切り係が未切り出し区間の最初の発話開始位置を
  自前で追跡する。VAD 自身は発話区間検出のみに専念させる
- **区間キュー `ChunkQueue`**: 成功した区間だけを先頭から取り除く。終了・中止で
  閉じたら新しい区間は来ない。止まったカードの声はここに残る
- **文字起こし係 `Transcriber`**: 録音中から区間キューの先頭を1件ずつ送り、
  成功順 = 区間順に `recognized {session_id, chunk_index, text}` を出す。カード内は
  **厳密に直列**。送信の失敗は自動で再送し、打ち切ったら止まって手動再試行を待つ
  (「STT 送信の失敗とリトライ」章参照。録音は継続する)
- **STT クライアント `SttClientPort`** (`MaiTranscribeClient` / `GeminiTranscribeClient`):
  WAV を1回送って文字を返す (`transcribe`) のと、例外の分類 (`classify_error`) だけを持つ
- **終了は送信を待たない**: `stop_session()` はマイクを外し、区切り係に残りを
  切らせ (声があれば積む)、区間キューを閉じるだけで返る。送信の完了待ちは
  カード内のタスクが行い、終わったら `session_end` を出す。途中送信の応答待ち中に
  停止を押しても、停止・次の録音開始は待たされない

ライブラリは区間ごとの文字を持たない (`recognized` を順に知らせるだけ)。画面は
`recognized` を受けるたびに該当ブロックの末尾へ足し、履歴の `segments` は
Fraetor の区間の記録係 `SegmentRecorder` が組み立てる (「セグメント管理」章参照)。

## STT 送信の失敗とリトライ

バッチ STT (MAI / Gemini) の送信が一時的な通信エラー等で失敗しても、区間の
音声を失わずに送り直せるようにする。仕組み (区間の保持・自動再送・中止・手動再送) は
ライブラリ (カードの文字起こし係 `Transcriber`・止まったカードの保持係
`StalledCardRetention`) が持ち、Fraetor は設定値・[中止]・[再試行] ボタン・
保持数の値・表示・成功後の Herdr の扱いを持つ。

**設定の原則**: 自動で行う処理は録音開始時 (カード作成時) の設定を使い、手動の
再試行だけは押した時点の設定を使う。エンジンの選択・タイムアウト・リトライ・
校正のオン/オフとタイムアウトのすべてに適用する。STT の分は Fraetor の
`transcriber_config_fn` (「動的設定」章参照) をライブラリがカード作成時と再試行時に
1回ずつ呼んで写し取る。校正の分はブラウザがブロックに写し取る (「校正」参照)。

**自動リトライ (ライブラリ)**

- 対象: タイムアウト、通信エラー、HTTP 408/429/5xx、分類できない例外。それ以外の
  HTTP 4xx (401 等) は再送せずに止まる
- 1区間あたり最大 `stt.retry.max_retries` 回 (既定3)。間隔は 2秒→4秒→8秒…
- 1区間の上限時間 `stt.retry.segment_deadline_sec` (既定300秒、リトライ込み) を
  区間の初回送信から数える。1回の送信の待ち時間は
  `min(stt.<engine>.timeout_sec, 上限の残り)`。値はカードの設定の写しから読むので、
  送信中のカードに途中で変えた設定は効かない
- 回数を使い切る / 次の待ち時間が上限の残りを超える / 再送しても無駄なエラー、
  のいずれかで打ち切り、そのカードの送信は止まる。カード内は厳密に直列なので、
  止まった区間より後ろの区間も送られずに残る
- 録音中にリトライを使い切っても録音は続ける。`transcription_stalled` はその時点で
  出るが、止まったカードとしての確定 (`session_end {stalled: true}`) は終了・中止の後
- カード同士は独立・並列に処理するので、1枚のリトライ・停止が他のカードの
  文字起こしや確定を止めない
- タイムアウトした送信の裏スレッド (`to_thread`) は止められないので放置し、
  遅れて返った結果は捨てる (料金の二重発生は許容する)

**中止 (Fraetor の画面 → ライブラリ)**

- 録音中・文字起こし中・再試行中のブロックに [中止] ボタンを出す。
  `POST /api/sessions/{session_id}/cancel` が `RecordingSessionService.cancel_session()`
  を呼び、`{"accepted": bool}` を返す。録音中か停止後かで届け先を変えない
- 録音中のカードならマイクを外して停止の `status {recording: false,
  herdr_send_confirmed: false}` を出し、残りを切って区間キューを閉じる。
  文字起こし係は次の区間・次のリトライを読まずにやめ、応答待ちの通信は見捨てる
  (結果は捨てる)。送れていない区間はキューに残り、止まったカードになる
- 中止は `transcription_stalled {error_kind: "cancelled", message: "cancelled"}` →
  (停止後のカードなら `processing_done`) → `session_end {stalled: true}` の順に届く
- 受け付けるのは録音中か送信中のカードだけ。送り終えて確定を待つだけのカード・
  止まったカード・確定したカード・知らない session_id は `accepted: false`

**手動再試行 (Fraetor の画面 → ライブラリ)**

- 止まったカードに [再試行] ボタンを出す。`POST /api/sessions/{session_id}/retry`
  が `RecordingSessionService.retry_session()` を呼び、`{"accepted": bool}` を返す。
  押した時点の設定で STT クライアントを作り直し (Gemini に切り替えていれば Gemini)、
  残っている区間を先頭から送り直す。その区間の回数・上限はリセットされる。
  止まっていない・保持していないセッションへの要求、資格情報の無いエンジンを
  選んでいる場合は `accepted: false` (同時押し・複数ウィンドウからの重複はここで
  1回に絞られる)
- 状態の切り替えは SSE で行う (`processing` で失敗表示を解除し、再び
  `session_end` を待つ)。他のウィンドウから再試行された場合も同じ経路で追従する
- 止まったカードの音声はメモリにだけ保持する。保持するのは止まった順に直近
  `stalled_audio_retention_count` 件 (既定5。画面の表示ブロック数とは別の設定) で、
  外れたら捨てて `retry_expired` を配信する。画面は [再試行] を無効にして
  「音声の保持期限が切れました」を出す。失敗カードを画面に固定はしない。
  画面から消えたカードの音声を捨てる仕組みは docs/issues/0010
- 止まっている間は確定しない (コピー・履歴保存・Herdr 送信なし)。ただし
  ブロックの送信ボタンは textarea が空でなければ有効で、textarea の今の中身を
  校正を通さずに送る (送った後も [再試行] は残す。残りの区間を救うため)
- 成功後: 自動リトライで成功 → 通常どおり (Herdr 自動送信あり)。手動再試行で
  成功 (`session_end {retried_manually: true}`) → 確定のコピーだけ行い、Herdr
  へは自動送信しない (送るならブロックの送信ボタンで)

**画面の表示**

| SSE | 画面の動き |
|---|---|
| `processing` | 失敗表示を解除し、未完了に戻す (手動再試行の開始時にも来る) |
| `segment_retrying` | 状態表示欄に「⟳ 再試行中 (attempt/max_retries) — {理由}」(黄) |
| `transcription_stalled` | 状態表示欄に「⚠ 文字起こしに失敗しました({理由}: {message})」(赤)。同じ内容のエラートーストを、通常より長く出す。`error_kind: "cancelled"` のときは「中止しました」と出し、トーストは出さない |
| `session_end {stalled: true}` | `failed` にし、[再試行] ボタンを出す |
| `session_end {stalled: false}` | 再試行中の表示を消し、`retried_manually` を記録して自動確定へ |
| `retry_expired` | [再試行] を無効にし「音声の保持期限が切れました」(灰)。画面に無いセッションなら何もしない |

理由の表示は `timeout`→「タイムアウト」、`network`→「通信エラー」、
`http`→「HTTP {status_code}」、`cancelled`→「中止」、`other`→「エラー」。
`message` は最後の例外の先頭200文字 (タイムアウトは `timeout after {秒}s`)。

ページ再読み込み時のカード復元は対象外 (docs/issues/0006)。

## 動的設定 (DynamicSettings)

設定値は反映タイミングの違いで2種類に分かれる。

| | `Settings` | `DynamicSettings` |
|---|---|---|
| 構築 | 起動時に環境変数から1回 (`frozen`) | 起動時にJSONCから読み、実行中に差し替え可 (`frozen`) |
| 変更手段 | 環境変数 + プロセス再起動 | ブラウザの設定タブ (`PUT /api/settings`) |
| 反映 | 再起動時 | 次回利用時 (セッション開始時/校正実行時/SSE接続時/shutdown時) |

`src/shared/config/` に配置する (どの業務コンテキストにも属さない横断的関心事)。
`ports.py` の `SettingsRepositoryPort` (`get`/`update`) をポートとし、
`JsoncSettingsRepository` が `~/.voice-input/settings.jsonc` へ永続化する。

- 現在値はメモリ上に保持し、`get()` はファイルI/Oを伴わない
- ファイル不在時は各項目の説明コメント付きの雛形を書き出す。パース失敗時は
  警告ログを出して既定値へフォールバックする (`_load_secrets_or_empty` と同じ
  「起動を止めない」方針)
- バリデーション違反は**項目単位**で既定値に補い、他の項目の値は保つ。補った
  項目名は警告ログに出す。未知のキーは無視する。クロスフィールド制約
  (下記) の違反は関係する2項目だけを戻す
- STT の設定は `stt` 以下に入れ子で持つ: `stt.engine` (`mai` / `gemini`) と、
  エンジンごとの設定 `stt.mai` / `stt.gemini`。後者のモデル (型・範囲・選択肢・
  既定値) はライブラリが定義し (`SttEngineSpecPort.settings_model`)、Fraetor は
  埋め込むだけにする。エンジンの設定が互いに干渉しないよう、閉じた単位にしている。
  エンジン共通のリトライ設定 `stt.retry` も同じくライブラリのモデル
  (`SttRetryPolicy`) を埋め込む。`retry` の無い既存の設定ファイルは既定値で読める
- `stalled_audio_retention_count` (既定5、0以上) は止まったカードの音声を再試行の
  ために残す枚数。項目の無い既存の設定ファイルは既定値で読める
- `update()` はファイル全体を書き直すため、ユーザーが書いたコメントは失われる
  (設定画面経由の更新なので許容する)
- クロスフィールド制約: `segment_silence_sec < silence_timeout_sec`。逆転すると
  セグメントが1度も切り出されないままセッションがタイムアウトする

**動的化の対象**: `max_session_duration_sec` / `silence_timeout_sec` /
`segment_silence_sec` / `vad_threshold` / `stt.engine` / `stt.mai.*` /
`stt.gemini.*` / `stt.retry.*` / `stalled_audio_retention_count` /
`proofread_timeout_sec` / `shutdown_delay_sec` / `sse_keepalive_sec` /
`sound_enabled` / `sound_volume` / `herdr_slot_count` / `notify_empty_result`

**`Settings` に残すもの (動的化しない)**: `stt_sample_rate` (Singletonの
`audio_capture` に紐づき、マイクストリーム再起動が必要)、`proofread_prompt` /
`gemini_model` (校正クライアントのSingleton生成に紐づく)、`vertex_location`
(認証クライアントの再構築が必要)、`server_host` / `server_port` (TCP bindは
プロセス起動時に確定し原理的に変更不可)、`history_dir` (実行中の切り替えは
データ配置の整合性リスクが高い)。

**「次回利用時に反映」の実現方法**: 消費側は値をコピーして保持せず、利用する
瞬間に `settings_repository.get()` を呼ぶ。`vad_factory` はファクトリ関数が
`settings_repository` を受け取り、生成時に `get()` を読む。Singleton の
`RecordingSessionService` には値ではなく callable を渡す
(値を直接束縛すると起動時の値に固定される)。

- `transcriber_config_fn`: 呼ばれた時点の `settings.stt` から、選択中エンジンの
  `STT_ENGINE_SPECS[engine].create(credentials, sample_rate=..., settings=...)` で
  STT クライアントを作り、`timeout_sec` と `retry` を詰めた `TranscriberConfig` を
  返す。ライブラリはカード作成時と手動再試行時に1回ずつ呼び、カードの途中では
  呼ばない。資格情報の無いエンジンを選んでいると `ValueError` になり、録音開始なら
  `error` の配信、再試行なら `accepted: false` になる
- `retained_count_fn`: `stalled_audio_retention_count`
- `segment_silence_sec_fn` / `max_session_duration_sec_fn` / `silence_timeout_sec_fn`:
  録音開始時に評価する

## データフロー

録音の開始/停止 (レーン1) と文字起こし処理 (レーン2) は非同期に進行する。
レーン1が即座に完了することで、レーン2がまだ処理中でも次の録音を
すぐに開始できる (「文字起こしランナー」章参照)。

```
[録音開始 (POST /api/toggle-recording-and-send-to-herdr の場合のみ)]
  HerdrClientPort.get_focused_pane() で前面ペインの情報 (ID・タイトル) を
  自動取得 (取得失敗時は None のまま録音は開始する)
    -> RecordingSession.target_pane_id に記録 (タイトルはドメインには保持せず
       SSE配信のみに使う)

[録音開始 (共通)]
  RecordingSessionService.start_session()
    -> transcriber_config_fn() で STT の設定の写し (TranscriberConfig: クライアント・
       タイムアウト・リトライ) を取り、カード (Card) を作って台帳に登録
    -> SSE("status", recording=true, session_id, target_pane_id,
       target_pane_label, herdr_requested)
    -> ブラウザ: ブロックを作り、校正のオン/オフとタイムアウトを写し取る

[レーン1: 録音中 (カードの区切り係 SegmentCutter)]
  マイク -> sounddevice(PCM, 常駐ストリーム) -> 区切り係 (バッファリング)
                                             -> SpeechActivityDetector (Silero VAD)

[録音中: 発話終了から3秒無音 (SegmentSilenceMonitor)]
  未切り出し区間を WAV の区間 (Chunk) にして区間キューに積む (応答は待たない)
    -> 文字起こし係 (Transcriber) が区間順に STT へ送信
       (失敗したら自動リトライ: SSE("segment_retrying", session_id, ...))
    -> 結果キュー -> 受け取り係 -> SSE("recognized", session_id, chunk_index, text)
       -> ブラウザ: session_idに対応するブロックのtextareaに逐次追記
          (録音を止めずにテキストが確定していく)
       -> Fraetor の区間の記録係 (SegmentRecorder) が {chunk_index: text} を記録
    -> 無音が続く間は3秒おきに再発火するが、送るものがなければ何もしない

[再トグル or 10分経過 or 発話終了から2分間無音]
  録音停止 (マイクを外し、未切り出し区間に発話があれば最後の区間を積み、
            区間キューを閉じる)
    -> ここで即座にstop_session()が返る (次のstart_session()をすぐ受付可能)
    -> SSE("status", recording=false, session_id, herdr_send_confirmed) をブラウザに送信
       (herdr_send_confirmed は /api/toggle-recording-and-send-to-herdr の
       2回目呼び出し時のみ true になる)

[中止 (POST /api/sessions/{id}/cancel)]
  録音中なら上と同じく録音を止めて停止の status を出す。文字起こし係をやめさせ、
  送れていない区間はキューに残す
    -> SSE("transcription_stalled", error_kind="cancelled") -> session_end {stalled: true}

[レーン2: 文字起こし (カードごとのタスクで並列処理)]
  SSE("processing") -> 文字起こし係が区間キューを空にするか止まるまで送る
    -> recognized  -> SSE("recognized", session_id, chunk_index, text)
       -> ブラウザ: session_idに対応するブロックのtextareaに逐次反映
    -> SSE("processing_done")
    -> 止まった場合: SSE("transcription_stalled") の後 session_end {stalled: true}。
       保持係 (StalledCardRetention) に渡り、確定はせず、
       [再試行] (POST /api/sessions/{id}/retry) を待つ
       (「STT 送信の失敗とリトライ」章参照)
    -> 成功した場合: SessionFinalizationHookPort に基本情報 (RecordingSession) を渡す
       -> DictationSessionFinalizationAdapter が区間の記録係から区間を取り出して
          FinalizedSession を作り、PendingSessionStore に登録
       -> session_end {stalled: false, retried_manually} をブラウザに送信
    -> ブラウザ: 宛先キーごとに、最も古い未確定・未失敗セッションが完了済みなら
       (カードの校正の写しが ON なら) POST /api/proofread {text, timeout_sec} で校正
       -> Vertex AI Gemini で校正 -> ブロックのtextarea更新
    -> ブラウザが session_id + textareaの内容を POST /api/finalize-session で送信
    -> pyperclip にコピー
    -> JSONL に保存 (text フィールドは校正/編集済みテキスト)
    -> ブラウザ: そのブロックを確定済みにする (DOM上には残り続ける)。
       herdr_requested かつ herdr_send_confirmed が両方 true で手動再試行の
       成功でなければ、校正が成功していれば HerdrClientPort.send_text() で
       自動送信、失敗していればクリップボードへフォールバック (「Herdr連携による
       コピペ不要送信」章参照)
    -> テキストが空なら校正・Herdr 送信を飛ばし、finalize-session の後に
       ブロックを消す (サーバーはコピー・保存をしない)
```

**校正 (`POST /api/proofread`)**: 任意の `timeout_sec` (0より大きい) を受け、指定が
あればそれで打ち切る (`ProofreadTextUseCase.execute(text, *, timeout_sec=None)`)。
無ければ呼ばれた時点の `proofread_timeout_sec` を使う。画面は録音開始時
(ブロック作成時) にトグルの `proofreadEnabled` と読み込み済み設定の
`proofread_timeout_sec` をブロックに写し、確定時はその値を使う。手動再試行を
押したブロックは、押した時点の値に写し直す。録音後に校正をオフにしても、その
ブロックは録音開始時の設定で校正される。

## セグメント管理

ライブラリの実行時状態 (`RecordingSession`) と保存確定後のレコード
(`FinalizedSession`) はライフサイクル・不変条件が異なるため、別の集約として
モデル化する (詳細は「アーキテクチャ層構成」章参照)。

ライブラリ (v0.6.0) は区間ごとの文字を持たない。`RecordingSession` は基本情報
だけで、区間の文字は `recognized` で順に知らせるだけ。履歴の `segments` は Fraetor の
区間の記録係 `SegmentRecorder` (`transcript_history/application/`) が組み立てる。

- 拡声器 (`EventBroadcasterPort`) を購読するバックグラウンドタスクで `recognized` を
  受け、session_id ごとに `{chunk_index: text}` を持つ (購読は lifespan で開始・停止)
- 確定時 (`on_session_finalized`) に区間番号順に取り出して `Segment` の列にし、
  取り出したら捨てる。購読タスクが追いついていない分は取り出す前にその場で処理する
- `retry_expired` (止まった音声を保持から外した) を受けたセッションは捨てる。
  確定も保持切れも来ないセッション (shutdown で待ちきれなかった等) に備え、
  直近 100 セッションを超えたら古いものから捨てる

```python
# dictation/domain/models.py (ライブラリ)
class RecordingSession(BaseModel):
    id: str  # UUID
    started_at: datetime
    target_pane_id: str | None = None  # Herdr送信先 (録音開始時に自動取得)


class Chunk(BaseModel):  # 区切り係が切り出した1区間
    chunk_index: int
    wav: bytes
    phase: Literal["flush", "stop"]


# transcript_history/domain/models.py
class Segment(BaseModel):
    chunk_index: int
    text: str  # STT の認識結果


class FinalizedSession(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    segments: list[Segment]  # 区間の記録係から区間番号順に取り出したもの
    started_at: datetime
    ended_at: datetime
    timed_out: bool  # セッション時間上限で終了したか
```

## 履歴保存 (JSONL)

ファイル: `~/.voice-input/history.jsonl`

```jsonl
{"id":"a1b2c3","started_at":"2026-04-04T14:28:00","ended_at":"2026-04-04T14:28:15","timed_out":false,"text":"了解です","segments":[{"text":"了解です"}]}
{"id":"d4e5f6","started_at":"2026-04-04T14:32:00","ended_at":"2026-04-04T14:32:30","timed_out":false,"text":"明日の会議の資料を準備しておいてください。よろしくお願いします。","segments":[{"text":"明日の会議の資料を準備しておいてください。"},{"text":"よろしくお願いします。"}]}
```

## 設定値の既定値

反映タイミングの違いによる2種類の区分は「動的設定 (DynamicSettings)」章を参照。

```python
# --- DynamicSettings (~/.voice-input/settings.jsonc、設定タブから変更可能) ---
max_session_duration_sec = 600  # 最大セッション時間 (10分)
silence_timeout_sec = 120  # 発話終了からの無音タイムアウト (2分)
segment_silence_sec = 3.0  # 無音区切り (逐次文字起こし)。上記より小さいこと
vad_threshold = 0.5  # 発話判定の閾値 (0.0〜1.0)
stt.engine = "mai"  # 使う認識エンジン (mai / gemini)。次のセッションから反映
stt.mai.locale = "ja"  # MAI: 認識ロケール
stt.mai.model_name = "MAI-Transcribe-2"  # MAI: 認識モデル (対応モデルのみ選択可)
stt.mai.transcribe_style = "clean"  # MAI: 出力 (clean/verbatim)
stt.mai.timeout_sec = 60  # MAI: 認識APIタイムアウト
stt.gemini.location = "global"  # Gemini: Vertex AI ロケーション (global / us / eu)
stt.gemini.language_code = "ja-JP"  # Gemini: 言語コード
stt.gemini.timeout_sec = 60  # Gemini: 認識APIタイムアウト
stt.retry.max_retries = 3  # 1区間あたりの自動リトライ回数 (エンジン共通)
stt.retry.segment_deadline_sec = 300  # 1区間の文字起こし上限時間 (リトライ込み)
sound_enabled = true  # 録音の開始・停止の効果音
sound_volume = 0.3  # 効果音の音量 (0.0〜1.0)
proofread_timeout_sec = 15  # 校正APIタイムアウト
shutdown_delay_sec = 0.5  # 終了リクエストからプロセス終了までの遅延
sse_keepalive_sec = 15  # SSEキープアライブ送信間隔
herdr_slot_count = 4  # メイン画面に同時表示するブロック数
stalled_audio_retention_count = 5  # 止まったカードの音声を再試行のために残す枚数
notify_empty_result = true  # 認識結果が空のカードを消したときにトーストを出す

# --- Settings (環境変数、変更には再起動が必要) ---
STT_SAMPLE_RATE = 16000  # 音声サンプルレート
VERTEX_LOCATION = "global"  # Vertex AI エンドポイント (preview モデルはグローバルのみ)
GEMINI_MODEL = "gemini-3.1-flash-lite-preview"  # 校正用モデル
```

## アーキテクチャ層構成

`src/` は Domain / Application / Infrastructure / Presentation の4層構成を
取る。境界づけられたコンテキストは単一で、内部を `transcript_history`
(確定履歴CRUD) / `proofreading` (校正) / `stt_stats` (STT応答時間の統計) の
モジュールに分割し、各モジュール内をレイヤー化する
(`shared/` は横断的インフラ、`presentation/` はHTTP層)。

録音・認識・タイムアウトを担う `dictation` は外部ライブラリ
[fraetor-dictation](https://github.com/sniper-fly/fraetor-dictation) に
切り出した (importパッケージ名は `dictation`)。ライブラリ内部も同じ
Domain / Application / Infrastructure の3層構成で、Fraetor側からは
`containers.py` でのみ組み立てる。Fraetor固有の振る舞いは、ライブラリが
公開するポートを `transcript_history` 等のアダプタが
実装して接続する (下記「dictationライブラリとの接続点」参照)。

```
transcript_history/
├── domain/            # FinalizedSession, HistoryRepositoryPort, ClipboardPort
├── application/        # FinalizeSessionUseCase, PendingSessionStore,
│                        # DictationSessionFinalizationAdapter, SegmentRecorder
└── infrastructure/     # JsonlHistoryRepository, PyperclipClipboard

proofreading/
├── domain/            # ProofreadResult, ProofreadingPort
├── application/        # ProofreadTextUseCase
└── infrastructure/     # VertexGeminiProofreader

shared/                 # Settings, Secrets, DynamicSettings +
│                        # SettingsRepositoryPort/JsoncSettingsRepository,
│                        # ProcessShutdownerPort (横断的)
└── herdr/              # HerdrClientPort/HerdrSocketClient。どの境界づけ
                         # られたコンテキストにも属さない外部システムクラ
                         # イアントという点でDynamicSettingsと同じ配置

presentation/           # FastAPIルート・スキーマ (HTTP変換のみ)
```

### dictationライブラリとの接続点

`dictation` (外部ライブラリ) はFraetor固有の型を一切参照しない。Fraetor側の
関心事は、ライブラリが公開するポートをアダプタが実装することで接続する
(依存性逆転)。`containers.py` のみが両者を知る。

| ライブラリのポート | Fraetor側の実装 | 役割 |
|---|---|---|
| `RecognizedTextTransformPort` | (未接続) | 認識テキストを流す前の変換 (任意)。スクリーンショットによる意図翻訳は削除した。将来は VS Code / Chrome 拡張などの専用の材料取得で作り直す (区間ごとの付加情報の口は docs/issues/0011) |
| `SessionFinalizationHookPort` | `transcript_history.DictationSessionFinalizationAdapter` | 文字起こし完了時に、基本情報 (`RecordingSession`) と区間の記録係の区間から `FinalizedSession` を作り `PendingSessionStore` に積む (必須) |
| `SttLatencyHookPort` | `stt_stats.SttLatencyRecorder` | STT 1リクエストごとの応答時間を記録する (任意) |
| `EventBroadcasterPort` (購読) | `transcript_history.SegmentRecorder` | `recognized` / `retry_expired` を購読し、区間ごとの文字を記録する |

動的設定 (`DynamicSettings`) はライブラリに渡さず、`containers.py` が
`Callable[[], T]` に変換して注入する。呼び出し時に評価されるため、設定画面の
変更は次のセッションから反映される。

STT は `containers._transcriber_config_fn` が、呼ばれるたび (カード作成時と手動
再試行時) に `stt.engine` を読み、ライブラリのレジストリ (`STT_ENGINE_SPECS`:
エンジン名 → `SttEngineSpecPort`) から仕様を引いて `create()` で STT クライアント
(`SttClientPort`) を作る。エンジンの設定は値で、資格情報は `SttCredentials` で渡す。
必要な資格情報が無いエンジンを選んだ場合は `ValueError` になり、録音開始なら
`error` の配信、再試行なら `accepted: false` で原因が分かる。

## STT応答時間の計測 (stt_stats)

STTが遅い日に別のエンジンへ切り替える判断材料として、エンジン別の応答時間を
記録し、統計タブに表示する。

- ライブラリ: 文字起こし係 (`Transcriber`) が送信前後を `time.monotonic()` で測り、
  成功・失敗・タイムアウトのいずれでも `SttLatencyHookPort.on_stt_completed` に
  通知する (`engine` は `SttClientPort.engine_name`。中止で見捨てた送信は通知しない)
  (口だけ。フックの例外は握り潰し、録音を止めない)。測るのは送信前後のみで、
  WAV化は含まない。全エンジンで同じ位置を測る
- Fraetor `src/stt_stats/`: `SttLatencyRecorder` が通知を `SttLatencySample` として
  `{history_dir}/stt_latency.jsonl` に追記する (`JsonlLatencyRepository`)。
  `SummarizeLatencyUseCase` が期間 (`today` = ローカル0時から / `7d`) 内を
  エンジン別に集計する (件数・平均・中央値・p95・最大・失敗率・直近推移)。
  時間の統計は成功した送信のみで、失敗は失敗率に数える。p95 は最近傍順位法。
  応答時間の大半は音声長によらない固定の遅延のため、全体に加えて音声長の帯
  (3秒未満 / 3〜10秒 / 10秒以上) ごとにも集計し、同じ長さ同士で比べられるようにする。
  音声1秒あたりの処理時間 (RTF) も併記する。短い発話が多いほど大きく出るため、
  RTF だけでエンジンを比べない前提の補助指標。求め方は応答時間の合計 ÷ 音声長の
  合計 (1件ごとの比の平均にしない)
- `GET /api/stats/stt?period=today|7d` が集計と現在選択中のエンジンを返す
- 記録には `audio_duration_sec` も残しており、帯別集計とRTFに使う。音声長との関係を
  直線で当てはめて固定部分と比例部分に分ける案は、実データがたまってから判断する

## 効果音

録音の開始と停止を耳で区別できるようにする。ブラウザ側の Web Audio による
合成音で、素材ファイルや静的配信は持たない。開始=上昇2音 (660→880Hz)、
停止=下降2音 (880→550Hz)。SSE `status` の `recording` が**変化したときだけ**
鳴らし、接続直後の現在状態では鳴らさない。ページ読み込み時に `AudioContext` を
作って `resume()` を試し、ブラウザが操作なしの再生を許せばそのまま鳴る。許さない
場合に備えて、ユーザー操作 (`pointerdown`/`keydown`) でも `resume()` する。
録音はページ外のホットキーで始めるため、効果音が有効なのに `AudioContext` が
`running` でない間はステータスバーに 🔇 を出し、鳴らない理由に気付けるようにする
(🔇 のクリックで有効化される)。

依存方向: `Presentation → Application → Domain`、`Infrastructure → Domain`
(逆方向のimportは禁止)。Domain層はPydantic以外のサードパーティSDKに依存しない。
外部依存 (STT/Audio/Proofreading/履歴永続化/クリップボード/SSE配信/プロセス
制御) はすべて対応モジュールの `domain/ports.py` にポート (ABC) を定義し、
`infrastructure/` 配下が実装する。この依存方向は `import-linter`
(`pyproject.toml` の `[tool.importlinter]`) により機械的に検証しており、
`uv run lint-imports` が `check_code_quality.sh` の一部として実行される。

DIコンテナ (`dependency-injector`) を `src/containers.py` の `Container` に
一元化する。FastAPIルートへの `@inject`/`Provide[]` wiring は mypy strict
との相性問題があるため使わず、`presentation/app.py` の lifespan 内で
Containerから取得したインスタンスを `app.state` に明示的に代入する。

## 文字起こしランナー

録音 (マイク) のライフサイクルと文字起こし処理 (STT API呼び出しを含む
重い処理) を分離し、文字起こし処理中でも次の録音をすぐに開始できるように
している。仕組みはライブラリ (fraetor-dictation v0.6.0) の「カード単位の
一方通行の流れ」で、Fraetor は `RecordingSessionService` を組み立てて HTTP から
呼ぶだけ。

- **`RecordingSessionService`** (窓口): HTTP からの開始・終了・中止・再試行を
  受ける。開始ならカードを作って台帳に登録しマイクをつなぐ。それ以外は台帳で
  カードを引いて呼ぶ。終了・中止・再試行は受け付けの処理だけをしてすぐ返り、
  確定 (確定フック・`session_end`・保持係への通知) はカード内のタスクが行う。
  最大長・無音での自動終了 (`SessionTimeoutMonitor`) も持つ
- **`CardRegistry`** (台帳): カードの登録・session_id で引く・外す。`DONE` に
  なったカードは外す。shutdown 時に動いているカードを待つ
- **`Card`** (カード): 1回の録音。区切り係・区間キュー・文字起こし係・結果キュー・
  受け取り係・設定の写しを束ね、状態 `RECORDING` → (終了) → `TRANSCRIBING` →
  `DONE`、またはリトライを使い切る・中止で `STALLED`、`STALLED` → (再試行) →
  `TRANSCRIBING` を持つ。各係は「逐次文字起こし (無音区切り)」章参照
- **`StalledCardRetention`** (保持係): 止まったカードを止まった順に直近
  `retained_count_fn()` 枚 (Fraetor では `stalled_audio_retention_count`) だけ残す。
  外したカードは声を捨て、台帳から外し、`retry_expired` を配信する
- 終了時は `shutdown(timeout)` で、録音中なら先に終了してから台帳のカードの確定を
  `timeout` 秒まで待つ。待ちきれなかったカードは配信せずに止める

SSE イベント一覧 (`status` 以外はすべて発生元セッションの `session_id` を含む):

| イベント | 内容 |
|---|---|
| `status` | 録音状態。開始 `{recording: true, session_id, target_pane_id, target_pane_label, herdr_requested}`、停止 `{recording: false, session_id, herdr_send_confirmed}` (中止で録音が止まったときも出す) |
| `recognized` | `{chunk_index, text}`。区間の認識結果 (区間順に届く) |
| `processing` / `processing_done` | 終了後・手動再試行の開始時の文字起こし処理の開始/終了。録音中の中止では出ない |
| `segment_retrying` | `{attempt, max_retries, wait_sec, error_kind, status_code}`。`wait_sec` 秒後に `attempt` 回目の再送をする |
| `transcription_stalled` | `{chunk_index, error_kind, status_code, message}`。自動リトライを打ち切って止まった。中止は `{error_kind: "cancelled", message: "cancelled"}` |
| `session_end` | `{stalled: true}` (止まった) / `{stalled: false, retried_manually}` (確定) |
| `retry_expired` | 止まったカードの音声を保持数から外して捨てた |
| `error` | `{message}`。録音の開始に失敗した |

セッション分離 (`session_id`によるクロスセッション分離): ブラウザは
`session_id` ごとに独立した状態を持つブロックを表示し、各ブロックの
textareaにはそのセッション専用の内容のみが反映される (詳細は
「セッション管理」章参照)。サーバー側の
確定待ちセッションも単一値ではなく `PendingSessionStore` が
`list[FinalizedSession]` で保持し、`finalize-session` リクエストの
`session_id` で個別に取り出す (`PendingSessionStore.pop`)。これにより、複数セッションの文字起こしが連続
完了しても後発が前発を上書きすることはなく、直列利用・並行利用のいずれでも
各セッションの結果が個別に完全に保存される。区間の記録係も session_id ごとに
記録を分けるので、セッション同士の区間は混ざらない。

カードを並列に処理する理由: 1枚のカードの送信がリトライ中・停止中でも、
後のカードの文字起こしと確定を止めないため。サーバー側の確定通知は完了順に
なるが、ブラウザの表示キュー (`sessionQueue`、「セッション管理」章参照) が
宛先キーごとに録音順に確定し、止まったカードは飛ばす。

既知の制約 (設計上受け入れているもの):

- **体感遅延**: 各セッションの`recognized`はそのセッション専用の
  ブロックに即時反映されるが、校正・確定 (`finalize-session`) は宛先キーごとに
  最も古い未確定・未失敗セッションから順に1件ずつ行われる。同じ宛先の前の
  カードがリトライ中だと、後のカードは文字起こしが終わっていても確定を待つ
  (待ち時間の上限は `stt.retry.segment_deadline_sec`。待ちきれなければ [中止] で
  前のカードを止められる。「セッション管理」「Herdr連携によるコピペ不要送信」章参照)。
  別のタブ宛てのカードは待たない。
- **メモリ**: 生 PCM は区切り係が最後の切り出しで解放するが、未送信区間の WAV は
  送信に成功するまで区間キューが持つ。処理中のカード数に上限は設けない。止まった
  カードは保持数 (`stalled_audio_retention_count`) までしか残さない。
- **UI**: 処理中のカードが複数あっても件数表示等は行わない。

## Herdr連携によるコピペ不要送信

文字起こし結果を、対象のターミナル (Herdr管理下のペイン、典型的には
Claude Code等のコーディングエージェント) へクリップボード経由の手動貼り付け
なしに直接送信する機能。宛先確定は録音開始時点の「前面のHerdrペイン」を
自動記録するデフォルト経路とし、ドロップダウンでの手動選択・手動送信ボタン
はそれを上書き/補完する経路として別に用意する (ショートカット一発運用を
崩さないため)。

### Herdrクライアント (`shared/herdr/`)

Herdrクライアント (Socket API通信 + CLI呼び出し) は、`dictation`/
`transcript_history`/`proofreading` のどの境界づけられたコンテキストにも
属さない外部システムへのクライアントであり、`DynamicSettings`と同じ理由で
`shared/herdr/`に配置する (「アーキテクチャ層構成」章参照)。

- `HerdrClientPort` (ABC): `get_focused_pane()` / `list_sessions()` /
  `send_text(pane_id, text)`。いずれも例外を投げず、取得・送信失敗時は
  `None`/`[]`/`False`を返す (呼び出し元に例外を伝播させない)
- `HerdrSocketClient`: Unix domain socket経由のSocket API呼び出し
  (`session.snapshot`/`pane.list`) と、`herdr agent prompt`
  (Enter送信込み) のCLI呼び出しで実装する。ソケットパス不在・接続失敗・
  タイムアウト・JSONパース失敗はすべて捕捉してログのみ出す。両APIとも
  ペインごとの`terminal_title_stripped`(無ければ`terminal_title`、それも
  無ければ`pane_id`) を人間向けタイトル (`HerdrSessionInfo.label`) として
  使う (Herdr側に専用の`label`/`title`フィールドは存在しない)

### エンドポイント

| エンドポイント | 役割 |
|---|---|
| `POST /api/toggle-recording-and-send-to-herdr` | 既存の`/api/toggle-recording`とは独立した新規トグル。1回目呼び出しで`get_focused_pane()`の結果を`target_pane_id`/`target_pane_label`として記録しつつ録音開始 (取得失敗時も両方`None`のまま録音は開始する)。2回目呼び出しで録音停止し、そのセッションを送信確定 (`herdr_send_confirmed=true`) としてマークする (即時送信はしない) |
| `GET /api/herdr-sessions` | 送信先ドロップダウン表示用のセッション一覧 (`HerdrClientPort.list_sessions()`の結果) |
| `POST /api/send-to-herdr` | 指定した`pane_id`へ`text`を送信する (手動送信ボタン・自動送信の両方から呼ばれる) |

`/api/toggle-recording-and-send-to-herdr`はブラウザのJSから直接叩かれず、
既存の`/api/toggle-recording`と同じく外部のショートカットスクリプト
(`toggle-recording-and-send-to-herdr.sh`) からcurlで叩かれる。フロントエンドは
このレスポンスを受け取れないため、必要な情報はすべてSSEの`status`イベント
(`target_pane_id`/`target_pane_label`/`herdr_requested`/`herdr_send_confirmed`)
経由で受け取る。

### 送信先の保持単位とタイミング

送信先はグローバル単一状態ではなく、`RecordingSession.target_pane_id`として
セッション (ブロック) 単位で保持する。後続録音で書き換わる誤送信事故を防ぐ
ため (既存の「セッション単位の状態管理」パターンとの一貫性)。

実際の送信は、既存の校正フロー (`POST /api/proofread` → `POST
/api/finalize-session`) が完了した時点で、送信確定済み
(`herdrRequested && herdrSendConfirmed`) のブロックについて自動的に行われる。
`herdrAutoSendAttempted`フラグで二重送信を防ぐ (SSE再接続時の`status`再送や、
「確定完了時」「送信確定イベント受信時」の両方から呼び出されても1回のみ送信)。
校正がタイムアウトした場合はHerdr送信を諦め、失敗トーストを出しつつ
クリップボードへフォールバックする。手動再試行で確定したブロック
(`retriedManually`) は、録音から時間が経っていて送信先の状況が変わっている
可能性があるため自動送信せず、送るならブロックの送信ボタンで送る。

### メイン画面のブロック表示

メイン画面は直近`herdr_slot_count`件 (既定4件、新しいものが上) を同時に
ブロック表示する (「ブラウザ UI」章参照)。各ブロックは個別の送信先
ドロップダウン (デフォルトは自動取得値、開いた時に`GET
/api/herdr-sessions`を取得) と個別の手動送信ボタンを持つ。送信ボタンは
そのブロックの確定 (校正完了/文字起こし確定) まで無効化され、
`target_pane_id`が無い場合はクリップボードコピーとして動作する。送るのは
常に textarea の今の中身。送信が止まったブロックでは textarea が空でない間だけ
有効になり、校正を通さずに送る。

複数ブロックのDOM要素はセッションIDごとに独立して生成し、確定・退避以外の
イベント (新規ブロック追加・古いブロックの削除) でのみDOM構造を作り直す。
既存ブロックの`<textarea>`/処理中表示は対象のブロック要素を直接更新する
方式とし、他ブロックの状態変化のたびに内容を再構築しない (ユーザーが
確定済みブロックのテキストを編集中に、別ブロックの完了によってその編集が
失われることを防ぐため)。表示件数の上限を超えたブロックは、確定済みまたは
送信が止まったものから順に表示対象から外れる。確定済みのものは履歴タブに
残るため内容は失われない。止まったものは履歴に無く、表示から外れた時点で
再試行もできなくなる。ただしその音声は、保持数 (`stalled_audio_retention_count`、
表示ブロック数とは別の設定) から外れるまでサーバーに残る (docs/issues/0010)。

## 技術スタック

| レイヤー | 技術 |
|---------|------|
| 録音トグル | HTTP API (`POST /api/toggle-recording`) + DE キーバインド |
| 音声キャプチャ | sounddevice |
| 発話区間検出 | Silero VAD (ローカル/オフライン、CPU) |
| STT | MAI Transcribe (azure-ai-transcription SDK) |
| テキスト校正 | Vertex AI Gemini (google-genai SDK) |
| サーバー | FastAPI + SSE |
| フロントエンド | HTMX + SSE + TailwindCSS (CDN) |
| 履歴保存 | JSONL (`~/.voice-input/history.jsonl`) |
| クリップボード | pyperclip (Linux: xclip/wl-copy, macOS: pbcopy を自動選択) |
| Herdr連携 | Unix domain socket (Socket API) + `herdr` CLI subprocess |
| DIコンテナ | dependency-injector |

## 非機能要件

| 項目 | 仕様 |
|------|------|
| 対応環境 | Linux (X11 / Wayland)、macOS (Apple Silicon) |
| 外部サービス | MAI Transcribe (Azure AI)、Google Cloud Vertex AI |
| 認証情報管理 | AWS SSM Parameter Store (SecureString) を AWS SSO セッション経由で取得。SSM パラメータ名は環境変数 `FRAETOR_SSM_*` で指定。起動時に1回取得 |
| パッケージ管理 | uv (pyproject.toml + uv.lock) |
| 設定ファイル | 起動時固定の値は環境変数 (`Settings`)。実行中に変更できる値は `~/.voice-input/settings.jsonc` (`DynamicSettings`、設定タブから編集)。詳細は「動的設定」章 |

## 将来課題

- 文字起こし中に次の録音を受け付ける機能は
  カード単位の録音サービス (fraetor-dictation v0.6.0) により解消済み
  (「文字起こしランナー」章参照)。
  `RecordingSessionService.stop_session()` は文字起こし完了を待たずに
  即座に返り、次の `start_session()` をすぐに受け付けられる
- 複数セッションが同時に文字起こし完了待ちになる場合の混線
  (クリップボード/履歴の上書き、textareaでの内容混在) は `session_id`
  によるセッション分離と `PendingSessionStore` のコレクション化、
  ブラウザ側の表示キュー (`sessionQueue`) により解消済み (「セッション管理」
  「文字起こしランナー」章参照)
- 処理中のジョブ数に上限は無く、録音開始の抑制は行わない
  (「文字起こしランナー」章の既知の制約を参照)
