"""ブラウザUI (Playwright) 経由のE2Eテスト。

実サーバー・実ブラウザ (Chromium) を使い、SSE受信→textarea更新→
履歴タブ操作までの一連のUI動作を検証する。
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

import httpx
import pyperclip

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.sync_api import Page, Route

_UI_WAIT_MS = 30_000  # Playwright の待機はミリ秒単位
_SESSION_END_WAIT_SEC = 30.0

_RECORD_CLIPBOARD_SCRIPT = (
    "window.__clipboardWrites = [];"
    " navigator.clipboard.writeText ="
    " (t) => { window.__clipboardWrites.push(t); return Promise.resolve(); };"
)

# 実 MAI の応答より必ず短いタイムアウトと、待ち時間 2 秒の再送 1 回で、
# 録音した区間を確実に「止まった」状態にする。
_STALLING_STT_SETTINGS = {
    "stt": {"mai": {"timeout_sec": 0.01}, "retry": {"max_retries": 1}}
}

# 止めたタイムアウトを既定 (60 秒) へ戻してから再試行する。
_RESTORE_STT_TIMEOUT_SCRIPT = """
async () => {
  const settings = await (await fetch('/api/settings')).json();
  settings.stt.mai.timeout_sec = 60;
  const res = await fetch('/api/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings),
  });
  return res.status;
}
"""


# 実 Chromium の自動再生ポリシーは起動フラグや利用履歴で変わるため、
# AudioContext を差し替えて「操作なしで再生を許すか」を決め打ちにする。
# 許さない場合も、ユーザー操作中 (transient activation) の resume() は通す。
_FAKE_AUDIO_CONTEXT_SCRIPT = """
window.AudioContext = class {
  constructor() { this.state = 'suspended'; this.onstatechange = null; }
  resume() {
    if (window.__autoplayAllowed || navigator.userActivation.isActive) {
      this.state = 'running';
      this.onstatechange?.();
    }
    return Promise.resolve();
  }
};
"""


_FAKE_EVENT_SOURCE_SCRIPT = """
window.EventSource = class {
  constructor() { this.listeners = {}; this.onerror = null; window.__sse = this; }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  close() {}
};
window.__emit = (type, data) => {
  const event = { data: JSON.stringify(data) };
  for (const fn of window.__sse.listeners[type] ?? []) fn(event);
};
"""


class TestBrowserUi:
    def test_sound_unlocks_without_interaction_when_autoplay_allowed(
        self, page: Page, fraetor_server_with_audio: Callable[[str], str]
    ) -> None:
        """正常系: 自動再生が許される環境では、ページを操作しなくても 🔇 が出ない。"""
        page.add_init_script(
            "window.__autoplayAllowed = true;" + _FAKE_AUDIO_CONTEXT_SCRIPT
        )
        page.goto(fraetor_server_with_audio("05_toggle_recording.wav"))

        page.wait_for_function("audioCtx?.state === 'running'", timeout=_UI_WAIT_MS)
        assert page.locator("#sound-locked").is_hidden()

    def test_sound_locked_indicator_click_unlocks_audio(
        self, page: Page, fraetor_server_with_audio: Callable[[str], str]
    ) -> None:
        """正常系: 自動再生が拒否されると 🔇 が出て、クリックで消えて鳴る状態になる。"""
        page.add_init_script(_FAKE_AUDIO_CONTEXT_SCRIPT)
        page.goto(fraetor_server_with_audio("05_toggle_recording.wav"))

        indicator = page.locator("#sound-locked")
        indicator.wait_for(state="visible", timeout=_UI_WAIT_MS)
        indicator.click()

        indicator.wait_for(state="hidden", timeout=_UI_WAIT_MS)
        assert page.evaluate("audioCtx.state") == "running"

    def test_recording_toggle_updates_textarea_via_sse(
        self, page: Page, fraetor_server_with_audio: Callable[[str], str]
    ) -> None:
        """正常系: 録音開始→SSE recognized受信→textarea反映→再トグルで停止表示"""
        base_url = fraetor_server_with_audio("05_toggle_recording.wav")
        page.goto(base_url)

        page.evaluate("fetch('/api/toggle-recording', {method: 'POST'})")
        page.wait_for_function(
            "document.getElementById('rec-label').textContent === '録音中'",
            timeout=_UI_WAIT_MS,
        )

        session_id = page.evaluate("sessionQueue[sessionQueue.length - 1].id")
        textarea = page.locator(f"#block-textarea-{session_id}")
        page.wait_for_function(
            f"document.getElementById('block-textarea-{session_id}').value.length > 0",
            timeout=_UI_WAIT_MS,
        )
        assert "トグル" in textarea.input_value()

        page.evaluate("fetch('/api/toggle-recording', {method: 'POST'})")
        page.wait_for_function(
            "document.getElementById('rec-label').textContent === '停止中'",
            timeout=_UI_WAIT_MS,
        )

    def test_history_delete_button_removes_card(
        self, page: Page, fraetor_server_with_audio: Callable[[str], str]
    ) -> None:
        """正常系: 履歴タブの削除ボタン押下→一覧から消える"""
        base_url = fraetor_server_with_audio("05_toggle_recording.wav")
        _run_one_session_and_finalize(base_url)

        page.goto(base_url)
        page.locator("#tab-history").click()
        history_list = page.locator("#history-list")
        delete_button_selector = "[onclick^='deleteHistory']"
        page.wait_for_function(
            f'document.querySelectorAll("{delete_button_selector}").length > 0'
        )
        assert history_list.locator("button", has_text="削除").count() >= 1

        history_list.locator("button", has_text="削除").first.click()
        page.wait_for_function(
            f'document.querySelectorAll("{delete_button_selector}").length === 0'
        )

    def test_main_copy_button_copies_textarea_content(
        self, page: Page, fraetor_server_with_audio: Callable[[str], str]
    ) -> None:
        """正常系: メイン画面のコピーボタン押下でtextareaの内容がクリップボードに渡る。

        ヘッドレス環境では `navigator.clipboard` へのOS権限が不安定なため、
        `writeText` を差し替えて呼び出し引数を記録する方式で検証する。
        """
        page.add_init_script(
            "window.__clipboardWrites = [];"
            " navigator.clipboard.writeText ="
            " (t) => { window.__clipboardWrites.push(t); return Promise.resolve(); };"
        )
        base_url = fraetor_server_with_audio("05_toggle_recording.wav")
        page.goto(base_url)

        page.evaluate("fetch('/api/toggle-recording', {method: 'POST'})")
        page.wait_for_function("sessionQueue.length > 0", timeout=_UI_WAIT_MS)
        session_id = page.evaluate("sessionQueue[sessionQueue.length - 1].id")
        page.wait_for_function(
            f"document.getElementById('block-textarea-{session_id}').value.length > 0",
            timeout=_UI_WAIT_MS,
        )
        expected_text = page.locator(f"#block-textarea-{session_id}").input_value()

        page.locator("#btn-copy-main").click()

        writes = page.evaluate("window.__clipboardWrites")
        assert writes == [expected_text]
        toast = page.locator("#copy-toast")
        page.wait_for_function(
            "!document.getElementById('copy-toast').classList.contains('opacity-0')"
        )
        assert toast.inner_text().strip() == "コピーしました"

    def test_history_card_click_copies_text_without_triggering_on_delete(
        self, page: Page, fraetor_server_with_audio: Callable[[str], str]
    ) -> None:
        """正常系: 履歴カードクリックでコピーされ、削除ボタンではコピーされない"""
        page.add_init_script(
            "window.__clipboardWrites = [];"
            " navigator.clipboard.writeText ="
            " (t) => { window.__clipboardWrites.push(t); return Promise.resolve(); };"
        )
        base_url = fraetor_server_with_audio("05_toggle_recording.wav")
        _run_one_session_and_finalize(base_url)

        page.goto(base_url)
        page.locator("#tab-history").click()
        history_list = page.locator("#history-list")
        page.wait_for_function(
            "document.querySelectorAll(\"[onclick^='deleteHistory']\").length > 0"
        )

        card = history_list.locator("div.bg-gray-800").first
        expected_text = card.locator("div.text-sm").inner_text()
        card.click()
        assert page.evaluate("window.__clipboardWrites") == [expected_text]
        page.wait_for_function(
            "!document.getElementById('copy-toast').classList.contains('opacity-0')"
        )

        history_list.locator("button", has_text="削除").first.click()
        assert page.evaluate("window.__clipboardWrites") == [expected_text]

    def test_two_consecutive_recordings_do_not_mix_across_blocks(
        self, page: Page, fraetor_server_with_audio: Callable[[str], str]
    ) -> None:
        """正常系: 録音A→確定完了→録音Bと直列で行った場合、
        (1) Aのブロックは確定後もDOM上に残り続け (複数ブロック同時表示)、
        (2) Bはセッションごとに独立した別のブロック要素として生成され、
        (3) Bのブロックの内容にAの文字列が混入しない
        ことを検証する (ブロックがセッションIDごとに独立したDOM要素であり、
        単一要素を使い回さないことの回帰テスト)。
        """
        base_url = fraetor_server_with_audio("04_short_utterance.wav")
        page.goto(base_url)

        # 録音A: トグルON→(無音タイムアウトより先に)OFF
        page.evaluate("fetch('/api/toggle-recording', {method: 'POST'})")
        page.wait_for_function(
            "document.getElementById('rec-label').textContent === '録音中'",
            timeout=_UI_WAIT_MS,
        )
        session_id_a = page.evaluate("sessionQueue[sessionQueue.length - 1].id")
        page.wait_for_timeout(2000)
        page.evaluate("fetch('/api/toggle-recording', {method: 'POST'})")
        page.wait_for_function(
            "document.getElementById('rec-label').textContent === '停止中'",
            timeout=_UI_WAIT_MS,
        )

        textarea_a_id = f"block-textarea-{session_id_a}"
        page.wait_for_function(
            f"document.getElementById('{textarea_a_id}').value.length > 0",
            timeout=_UI_WAIT_MS,
        )
        text_after_a = page.locator(f"#{textarea_a_id}").input_value()
        assert text_after_a.strip(), "録音Aの結果が表示されなかった"

        # 確定 (finalize-session) 処理が完了するまで待つ
        page.wait_for_function(
            f"sessionQueue.find(s => s.id === '{session_id_a}')?.finalized === true",
            timeout=_UI_WAIT_MS,
        )

        # 録音B: 同じ音声を再度録音し、Aとは別のブロックが生成されることを確認する
        page.evaluate("fetch('/api/toggle-recording', {method: 'POST'})")
        page.wait_for_function(
            "document.getElementById('rec-label').textContent === '録音中'",
            timeout=_UI_WAIT_MS,
        )
        page.wait_for_function(
            "sessionQueue.length > 0"
            f" && sessionQueue[sessionQueue.length - 1].id !== '{session_id_a}'",
            timeout=_UI_WAIT_MS,
        )
        session_id_b = page.evaluate("sessionQueue[sessionQueue.length - 1].id")
        assert session_id_b != session_id_a, "Bが新しいブロックとして生成されなかった"
        # Aのブロックは確定後もDOM上に残り、内容が保持され続ける (複数ブロック表示)。
        assert page.locator(f"#block-{session_id_a}").count() == 1, (
            "確定済みのAのブロックが録音B開始時に消えている"
        )

        page.wait_for_timeout(2000)
        page.evaluate("fetch('/api/toggle-recording', {method: 'POST'})")
        page.wait_for_function(
            "document.getElementById('rec-label').textContent === '停止中'",
            timeout=_UI_WAIT_MS,
        )

        textarea_b_id = f"block-textarea-{session_id_b}"
        page.wait_for_function(
            f"document.getElementById('{textarea_b_id}').value.length > 0",
            timeout=_UI_WAIT_MS,
        )
        text_after_b = page.locator(f"#{textarea_b_id}").input_value()

        assert text_after_b.strip(), "録音Bの結果が表示されなかった"
        # 同一音声ファイルのため認識結果は同一になり得るが、Aの文字列がBの
        # ブロックに継ぎ足されていれば重複して出現するため、出現回数で検出する
        # (「含んでいない」ことではなく「二重に含まれていない」ことを検証する)。
        assert text_after_b.count(text_after_a.strip()[:5]) <= 1, (
            "Bのブロックに前セッションの内容が継ぎ足されている"
        )


class TestSttFailureUi:
    def test_stalled_card_can_be_retried_without_herdr_auto_send(
        self, page: Page, fraetor_server_with_audio: Callable[..., str]
    ) -> None:
        """異常系→回復: 止まったカードに失敗表示・エラートースト・[再試行]が出て、
        タイムアウトを戻して再試行すると文字起こしされ確定する。

        Herdr 送信付きで録音・停止したカードでも、手動再試行で成功した後は
        Herdr へ自動送信しない。送信 API は横取りして記録だけにする
        (Herdr が動いている環境で実際のペインへ文字を送らないため)。
        Herdr 未検出のときの自動送信はクリップボードへのコピーになるため、
        ブラウザからのクリップボード書き込みも無いことを確認する。
        """
        herdr_sends: list[str] = []

        def record_herdr_send(route: Route) -> None:
            herdr_sends.append(route.request.post_data or "")
            route.fulfill(json={"success": True})

        page.add_init_script(_RECORD_CLIPBOARD_SCRIPT)
        page.route("**/api/send-to-herdr", record_herdr_send)
        base_url = fraetor_server_with_audio(
            "05_toggle_recording.wav", settings_overrides=_STALLING_STT_SETTINGS
        )
        page.goto(base_url)

        session_id = _record_with_herdr_request(page)
        session = f"sessionQueue.find(s => s.id === '{session_id}')"
        page.wait_for_function(f"{session}?.failed === true", timeout=_UI_WAIT_MS)

        status = page.locator(f"#block-status-{session_id}")
        assert "文字起こしに失敗しました" in status.inner_text()
        assert "タイムアウト" in status.inner_text()
        assert "timeout after" in status.inner_text()
        toast = page.locator("#copy-toast")
        assert toast.inner_text() == status.inner_text()
        assert "text-red-300" in (toast.get_attribute("class") or "")
        assert page.evaluate(f"{session}.herdrSendConfirmed") is True

        # 失敗したカードの送信ボタンは、textarea に中身があるときだけ有効
        textarea = page.locator(f"#block-textarea-{session_id}")
        send_button = page.locator(f"#block-send-{session_id}")
        assert textarea.input_value() == ""
        assert send_button.is_disabled()
        textarea.fill("手で書いた文")
        assert send_button.is_enabled()
        textarea.fill("")
        assert send_button.is_disabled()

        assert page.evaluate(_RESTORE_STT_TIMEOUT_SCRIPT) == 200
        retry_button = page.locator(f"#block-retry-{session_id}")
        assert retry_button.is_visible()
        retry_button.click()

        page.wait_for_function(
            f"{session}?.finalized === true && finalizingKeys.size === 0",
            timeout=_UI_WAIT_MS,
        )
        assert "トグル" in textarea.input_value()
        assert retry_button.is_hidden()
        assert page.evaluate(f"{session}.retriedManually") is True
        assert herdr_sends == []
        assert page.evaluate("window.__clipboardWrites") == []


class TestEmptyResultUi:
    def test_empty_result_card_is_removed_with_toast(
        self, page: Page, fraetor_server_with_audio: Callable[..., str]
    ) -> None:
        """正常系: 無音だけのカードは消え、トーストが出て、履歴にも
        クリップボードにも何も残らない。"""
        sentinel = "空結果のテスト前から入っていた文字"
        pyperclip.copy(sentinel)  # type: ignore[no-untyped-call]
        base_url = fraetor_server_with_audio("03_silence_only.wav")
        page.goto(base_url)

        _record_silence_until_card_removed(page)

        page.wait_for_function(
            "document.getElementById('copy-toast').textContent"
            " === '認識結果がありませんでした'",
            timeout=_UI_WAIT_MS,
        )
        assert httpx.get(f"{base_url}/api/history").json() == []
        assert pyperclip.paste() == sentinel  # type: ignore[no-untyped-call]

    def test_empty_result_toast_can_be_turned_off(
        self, page: Page, fraetor_server_with_audio: Callable[..., str]
    ) -> None:
        """正常系: `notify_empty_result=false` では、カードは消えるがトーストは出ない。

        設定は起動前の設定ファイルで渡す (画面は起動時に読む)。
        """
        base_url = fraetor_server_with_audio(
            "03_silence_only.wav", settings_overrides={"notify_empty_result": False}
        )
        page.goto(base_url)

        _record_silence_until_card_removed(page)

        toast = page.locator("#copy-toast")
        assert toast.inner_text() == ""
        assert "opacity-0" in (toast.get_attribute("class") or "")


class _InterceptedUi:
    """SSE と API を横取りした画面。サーバーは画面と設定の配信だけに使う。

    SSE は `EventSource` を偽物に差し替え、テストから `__emit` でイベントを
    流す。校正・確定・Herdr 送信・中止の API は横取りして、届いた順に記録する
    (校正は文字に「校正:」を付けて返す)。
    """

    def __init__(self, page: Page, base_url: str) -> None:
        self.page = page
        self.proofread_requests: list[dict[str, object]] = []
        self.finalized: list[str] = []
        self.herdr_sends: list[tuple[str, str]] = []
        self.cancels: list[str] = []
        page.add_init_script(_FAKE_EVENT_SOURCE_SCRIPT + _RECORD_CLIPBOARD_SCRIPT)
        page.route("**/api/proofread", self._proofread)
        page.route("**/api/finalize-session", self._finalize)
        page.route("**/api/send-to-herdr", self._send_to_herdr)
        page.route("**/api/sessions/*/cancel", self._cancel)
        page.goto(base_url)
        page.wait_for_function("window.__sse !== undefined", timeout=_UI_WAIT_MS)

    def _proofread(self, route: Route) -> None:
        body = json.loads(route.request.post_data or "{}")
        self.proofread_requests.append(body)
        route.fulfill(json={"text": f"校正:{body['text']}", "proofread": True})

    def _finalize(self, route: Route) -> None:
        body = json.loads(route.request.post_data or "{}")
        self.finalized.append(body["session_id"])
        route.fulfill(json={"ok": True})

    def _send_to_herdr(self, route: Route) -> None:
        body = json.loads(route.request.post_data or "{}")
        self.herdr_sends.append((body["pane_id"], body["text"]))
        route.fulfill(json={"success": True})

    def _cancel(self, route: Route) -> None:
        self.cancels.append(route.request.url.split("/")[-2])
        route.fulfill(json={"accepted": True})

    def emit(self, event: str, data: dict[str, object]) -> None:
        self.page.evaluate("([t, d]) => window.__emit(t, d)", [event, data])

    def start(self, session_id: str, pane_id: str | None = None) -> None:
        """録音を始める (`pane_id` を渡すと、そのタブ宛ての Herdr 送信付き)。"""
        self.emit(
            "status",
            {
                "recording": True,
                "session_id": session_id,
                "target_pane_id": pane_id,
                "target_pane_label": pane_id,
                "herdr_requested": pane_id is not None,
            },
        )

    def stop(self, session_id: str, text: str) -> None:
        """1区間を認識させてから録音を止める (Herdr 送信は確定済み)。"""
        self.emit(
            "recognized", {"session_id": session_id, "chunk_index": 0, "text": text}
        )
        self.emit(
            "status",
            {
                "recording": False,
                "session_id": session_id,
                "herdr_send_confirmed": True,
            },
        )

    def end(self, session_id: str) -> None:
        self.emit(
            "session_end",
            {"session_id": session_id, "stalled": False, "retried_manually": False},
        )

    def wait_finalized(self, *session_ids: str) -> None:
        """カードの確定と、それに続く Herdr 自動送信が終わるまで待つ。"""
        ids = json.dumps(list(session_ids))
        self.page.wait_for_function(
            f"{ids}.every(id => sessionQueue.find(s => s.id === id)?.finalized)"
            " && finalizingKeys.size === 0",
            timeout=_UI_WAIT_MS,
        )

    def is_finalized(self, session_id: str) -> bool:
        return bool(
            self.page.evaluate(
                f"!!sessionQueue.find(s => s.id === '{session_id}')?.finalized"
            )
        )


class TestFinalizationOrderUi:
    def test_other_tab_is_not_blocked_but_same_tab_waits(
        self, page: Page, fraetor_server_with_audio: Callable[..., str]
    ) -> None:
        """タブA宛てのカード1がリトライ中でも、タブB宛てのカード2は先に
        Herdr へ送られる。同じタブA宛てのカード3はカード1を待ち、録音順に送られる。"""
        ui = _InterceptedUi(page, fraetor_server_with_audio("03_silence_only.wav"))

        ui.start("card1", "paneA")
        ui.stop("card1", "一")
        ui.emit(
            "segment_retrying",
            {
                "session_id": "card1",
                "chunk_index": 0,
                "attempt": 1,
                "max_retries": 3,
                "error_kind": "timeout",
                "status_code": None,
                "message": "timeout",
            },
        )
        ui.start("card2", "paneB")
        ui.stop("card2", "二")
        ui.end("card2")
        ui.start("card3", "paneA")
        ui.stop("card3", "三")
        ui.end("card3")

        ui.wait_finalized("card2")
        assert ui.herdr_sends == [("paneB", "校正:二")]
        assert not ui.is_finalized("card3")

        ui.end("card1")

        ui.wait_finalized("card1", "card3")
        assert ui.herdr_sends == [
            ("paneB", "校正:二"),
            ("paneA", "校正:一"),
            ("paneA", "校正:三"),
        ]

    def test_cards_without_destination_finalize_in_recording_order(
        self, page: Page, fraetor_server_with_audio: Callable[..., str]
    ) -> None:
        """Herdr に送らないカードは、1つの宛先 (クリップボード) として録音順に確定する。

        後のカードが先に文字起こしを終えても、前のカードの確定を待つ。
        """
        ui = _InterceptedUi(page, fraetor_server_with_audio("03_silence_only.wav"))

        ui.start("first")
        ui.stop("first", "前")
        ui.start("second")
        ui.stop("second", "後")
        ui.end("second")
        page.wait_for_timeout(500)
        assert ui.finalized == []

        ui.end("first")

        ui.wait_finalized("first", "second")
        assert ui.finalized == ["first", "second"]


class TestCancelUi:
    def test_cancelled_card_shows_cancelled_and_retry_without_error_toast(
        self, page: Page, fraetor_server_with_audio: Callable[..., str]
    ) -> None:
        """録音中のカードの[中止]で中止 API が呼ばれ、止まったカードは
        「中止しました」と[再試行]を出す。エラートーストは出さない。"""
        ui = _InterceptedUi(page, fraetor_server_with_audio("03_silence_only.wav"))
        ui.start("card")
        cancel_button = page.locator("#block-cancel-card")
        assert cancel_button.is_visible()

        with page.expect_request("**/api/sessions/card/cancel"):
            cancel_button.click()
        ui.emit(
            "status",
            {"recording": False, "session_id": "card", "herdr_send_confirmed": False},
        )
        ui.emit(
            "transcription_stalled",
            {
                "session_id": "card",
                "chunk_index": 0,
                "error_kind": "cancelled",
                "status_code": None,
                "message": "cancelled",
            },
        )
        ui.emit("session_end", {"session_id": "card", "stalled": True})

        page.locator("#block-retry-card").wait_for(state="visible", timeout=_UI_WAIT_MS)
        assert page.locator("#block-status-card").inner_text() == "中止しました"
        assert cancel_button.is_hidden()
        toast = page.locator("#copy-toast")
        assert toast.inner_text() == ""
        assert "opacity-0" in (toast.get_attribute("class") or "")
        assert ui.cancels == ["card"]


class TestProofreadSnapshotUi:
    def test_card_uses_proofread_settings_from_recording_start(
        self, page: Page, fraetor_server_with_audio: Callable[..., str]
    ) -> None:
        """録音開始後に校正をオフにしても、そのカードは録音開始時の設定
        (オン・その時点のタイムアウト) で校正される。次のカードは校正しない。"""
        ui = _InterceptedUi(
            page,
            fraetor_server_with_audio(
                "03_silence_only.wav", settings_overrides={"proofread_timeout_sec": 12}
            ),
        )
        page.wait_for_function("proofreadTimeoutSec === 12", timeout=_UI_WAIT_MS)
        assert page.locator("#proofread-toggle").inner_text() == "ON"

        ui.start("before_off")
        page.locator("#proofread-toggle").click()
        assert page.locator("#proofread-toggle").inner_text() == "OFF"
        ui.stop("before_off", "録音中に切った")
        ui.end("before_off")
        ui.wait_finalized("before_off")

        ui.start("after_off")
        ui.stop("after_off", "切った後")
        ui.end("after_off")
        ui.wait_finalized("after_off")

        assert ui.proofread_requests == [{"text": "録音中に切った", "timeout_sec": 12}]
        assert page.locator("#block-textarea-before_off").input_value() == (
            "校正:録音中に切った"
        )
        assert page.locator("#block-textarea-after_off").input_value() == "切った後"


def _record_with_herdr_request(page: Page) -> str:
    """Herdr 送信付きで録音を始め、少し話させてから同じ操作で停止する。"""
    page.evaluate("fetch('/api/toggle-recording-and-send-to-herdr', {method: 'POST'})")
    page.wait_for_function(
        "document.getElementById('rec-label').textContent === '録音中'",
        timeout=_UI_WAIT_MS,
    )
    session_id: str = page.evaluate("sessionQueue[sessionQueue.length - 1].id")
    page.wait_for_timeout(3000)
    page.evaluate("fetch('/api/toggle-recording-and-send-to-herdr', {method: 'POST'})")
    page.wait_for_function(
        "document.getElementById('rec-label').textContent === '停止中'",
        timeout=_UI_WAIT_MS,
    )
    return session_id


def _record_silence_until_card_removed(page: Page) -> None:
    page.evaluate("fetch('/api/toggle-recording', {method: 'POST'})")
    page.wait_for_function(
        "document.getElementById('rec-label').textContent === '録音中'",
        timeout=_UI_WAIT_MS,
    )
    session_id = page.evaluate("sessionQueue[sessionQueue.length - 1].id")
    page.wait_for_timeout(2000)
    page.evaluate("fetch('/api/toggle-recording', {method: 'POST'})")

    page.wait_for_function(
        f"!sessionQueue.some(s => s.id === '{session_id}')", timeout=_UI_WAIT_MS
    )
    assert page.locator(f"#block-{session_id}").count() == 0


def _run_one_session_and_finalize(base_url: str) -> None:
    with httpx.Client(base_url=base_url, timeout=None) as client:
        client.post("/api/toggle-recording")

        session_id = None
        deadline = time.monotonic() + _SESSION_END_WAIT_SEC
        with client.stream("GET", "/events") as sse_response:
            event_type = None
            for line in sse_response.iter_lines():
                if time.monotonic() > deadline:
                    msg = "session_end イベントが届かなかった"
                    raise TimeoutError(msg)
                if line.startswith("event: "):
                    event_type = line.removeprefix("event: ").strip()
                elif line.startswith("data: ") and event_type == "session_end":
                    session_id = json.loads(line.removeprefix("data: "))["session_id"]
                    break

        client.post(
            "/api/finalize-session",
            json={"session_id": session_id, "text": "履歴削除確認用"},
        )
