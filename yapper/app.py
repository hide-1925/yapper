"""常駐アプリ本体: ホットキー → 録音 → 認識 → 貼り付け を結線する。"""

from __future__ import annotations

import logging
import queue
import sys
import threading
import time
from typing import Callable, Optional

from .config import Config
from .hotkey import HotkeySpec, HotkeyTracker

log = logging.getLogger(__name__)


class RecordingController:
    """ホットキーのイベントを受けて録音の開始・終了を管理する（専用スレッド）。

    フックのスレッドからは post() でイベントを積むだけにして、
    マイクの開閉などの重い処理はこのスレッドで行う。
    """

    WATCHDOG_INTERVAL = 0.25

    def __init__(
        self,
        cfg: Config,
        engine,
        recorder,
        feedback,
        spec: HotkeySpec,
        tap_mask: Optional[Callable[[], None]] = None,
        key_is_down: Optional[Callable[[int], bool]] = None,
        force_release: Optional[Callable[[], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        on_session_start: Optional[Callable[[int], None]] = None,
        on_session_stop: Optional[Callable[[int], None]] = None,
        on_session_cancelled: Optional[Callable[[int], None]] = None,
        on_user_cancel: Optional[Callable[[int], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg
        # 録音の開始／終了（キーを離した）／取り消しの通知先（ポップアップ表示用）
        self.on_session_start = on_session_start
        self.on_session_stop = on_session_stop
        self.on_session_cancelled = on_session_cancelled
        # Esc で取り消したときの後始末（ポップアップを閉じる等）。このスレッドで呼ぶ
        self.on_user_cancel = on_user_cancel
        self._sid: Optional[int] = None
        self.engine = engine
        self.recorder = recorder
        self.feedback = feedback
        self.spec = spec
        self.tap_mask = tap_mask
        self.key_is_down = key_is_down
        self.force_release = force_release
        self.on_error = on_error
        self.clock = clock
        self._q: "queue.Queue" = queue.Queue()
        self.state = "idle"  # idle | recording | tail
        self._pressed_at = 0.0
        self._tail_deadline = 0.0
        self._next_watchdog = 0.0
        self._watchdog_misses = 0
        self._thread = threading.Thread(target=self._run, name="yapper-control", daemon=True)
        self._running = False

    # --- フックスレッドから呼ばれる ------------------------------------
    def on_press(self) -> None:
        self._q.put(("press", self.clock()))

    def on_release(self) -> None:
        self._q.put(("release", self.clock()))

    def on_cancel(self) -> None:
        self._q.put(("cancel", self.clock()))

    def cancel_by_user(self, sid: int) -> None:
        """Esc などでユーザーがセッション sid を取り消した。キューに積むだけ（フックのスレッドから呼べる）。"""
        self._q.put(("user_cancel", self.clock(), sid))

    # --- ライフサイクル ------------------------------------------------
    def start(self) -> None:
        self._running = True
        self._thread.start()

    def stop(self) -> None:
        self._q.put(("quit", self.clock()))
        self._thread.join(5.0)

    # --- 本体 ----------------------------------------------------------
    def _timeout(self) -> Optional[float]:
        now = self.clock()
        if self.state == "tail":
            return max(0.0, self._tail_deadline - now)
        if self.state == "recording":
            limit = self._pressed_at + self.cfg.hotkey.max_record_seconds
            nxt = min(limit, self._next_watchdog) if self.key_is_down else limit
            return max(0.0, nxt - now)
        return None

    def _run(self) -> None:
        while self._running:
            try:
                ev, t, *args = self._q.get(timeout=self._timeout())
            except queue.Empty:
                ev, t, args = "tick", self.clock(), []
            try:
                if ev == "quit":
                    self._finish(cancel=True)  # 終了操作中の録音は入力しない
                    self._running = False
                elif ev == "press":
                    self._handle_press(t)
                elif ev == "release":
                    self._handle_release(t)
                elif ev == "cancel":
                    self._handle_cancel("ショートカット操作と判断")
                elif ev == "user_cancel":
                    self._handle_user_cancel(args[0])
                elif ev == "tick":
                    self._handle_tick()
            except Exception as e:  # noqa: BLE001
                log.exception("録音制御でエラー")
                if self.on_error:
                    self.on_error(str(e))

    def _handle_press(self, t: float) -> None:
        if self.state == "tail":
            self._finish(cancel=False)
        if self.state != "idle":
            return
        if self.tap_mask is not None and self.spec.uses_win_or_alt:
            # Win/Alt を離したときにスタートメニューやメニューバーが開かないよう、
            # マイクを開く（時間がかかることがある）より先に送る
            self.tap_mask()
        self._sid = self.engine.begin_session()
        try:
            self.recorder.start()
        except Exception as e:  # noqa: BLE001
            self.engine.end_session(cancel=True)
            self._sid = None
            self.feedback.play("error")
            log.error("録音を開始できません: %s", e)
            if self.on_error:
                self.on_error(f"録音を開始できません: {e}")
            return
        self.state = "recording"
        self._pressed_at = t
        self._next_watchdog = self.clock() + self.WATCHDOG_INTERVAL
        self._watchdog_misses = 0
        self.feedback.play("start")
        self._notify(self.on_session_start, self._sid)

    def _handle_release(self, t: float) -> None:
        if self.state != "recording":
            return
        held = t - self._pressed_at
        if held < self.cfg.hotkey.min_hold_ms / 1000.0:
            self._handle_cancel(f"押下が短すぎる ({held * 1000:.0f}ms)")
            return
        self.feedback.play("stop")
        self.state = "tail"
        self._tail_deadline = self.clock() + self.cfg.audio.tail_ms / 1000.0
        self._notify(self.on_session_stop, self._sid)

    def _handle_cancel(self, why: str) -> None:
        if self.state == "idle":
            return
        log.info("録音を取り消しました（%s）", why)
        self._finish(cancel=True)

    def _handle_user_cancel(self, sid: int) -> None:
        # 録音中（または尾部録音中）のものが取り消し対象と同じセッションのときだけ止める。
        # Esc の直後に次の録音を始めていても、そちらは止めない。
        if self._sid == sid and self.state != "idle":
            self._handle_cancel("Esc")
        self._notify(self.on_user_cancel, sid)

    def _handle_tick(self) -> None:
        now = self.clock()
        if self.state == "tail" and now >= self._tail_deadline:
            self._finish(cancel=False)
        elif self.state == "recording":
            if now - self._pressed_at >= self.cfg.hotkey.max_record_seconds:
                log.warning("録音時間の上限 (%.0f 秒) に達したため録音を終了します", self.cfg.hotkey.max_record_seconds)
                self.feedback.play("stop")
                self._notify(self.on_session_stop, self._sid)
                self._finish(cancel=False)
                return
            if self.key_is_down is not None and now >= self._next_watchdog:
                self._next_watchdog = now + self.WATCHDOG_INTERVAL
                if self.spec.satisfied_by(vk for vk in self.spec.all_vks if self.key_is_down(vk)):
                    self._watchdog_misses = 0
                else:
                    self._watchdog_misses += 1
                    if self._watchdog_misses >= 2:
                        # キーを離したイベントを取りこぼした（ロック画面・UAC など）
                        log.warning("ホットキーが離されているのに解放イベントが届かなかったため、録音を終了します")
                        self._watchdog_misses = 0
                        if self.force_release is not None:
                            self.force_release()  # → on_release が積まれる
                        else:
                            self._handle_release(now)

    def _finish(self, cancel: bool) -> None:
        if self.state == "idle":
            return
        sid, self._sid = self._sid, None
        try:
            self.recorder.stop()
        finally:
            self.engine.end_session(cancel=cancel)
            self.state = "idle"
            if cancel:
                self._notify(self.on_session_cancelled, sid)

    @staticmethod
    def _notify(cb: Optional[Callable[[int], None]], sid: Optional[int]) -> None:
        if cb is not None and sid is not None:
            try:
                cb(sid)
            except Exception:  # noqa: BLE001
                log.exception("録音状態の通知でエラー")


class App:
    """Windows 用の常駐アプリ。"""

    def __init__(self, cfg: Config, use_tray: bool = True, dry_run: bool = False):
        self.cfg = cfg
        self.use_tray = use_tray
        self.dry_run = dry_run
        self.tray = None
        self.engine = None
        self.recorder = None
        self.inserter = None
        self.hook = None
        self.controller: Optional[RecordingController] = None
        self.popup = None
        self.popup_view = None
        self._esc_swallowed_at = 0.0
        self._stopped = threading.Event()
        from .feedback import Feedback

        self.feedback = Feedback(cfg.feedback.sounds, cfg.feedback.volume)

    # --- 状態表示 ------------------------------------------------------
    def _set_state(self, state: str, detail: str = "") -> None:
        log.debug("状態: %s %s", state, detail)
        if self.tray is not None:
            self.tray.set_state(state, detail)

    def _on_error(self, message: str) -> None:
        self._set_state("error", message)
        if self.tray is not None:
            self.tray.notify(message)

    # --- 起動 ----------------------------------------------------------
    def _setup(self) -> None:
        try:
            self._build()
        except Exception as e:  # noqa: BLE001
            log.exception("起動に失敗しました")
            self._on_error(f"起動に失敗しました: {e}")
            self.feedback.play("error")

    def _build(self) -> None:
        from .audio import MicrophoneRecorder
        from .hotkey import WindowsKeyboardHook
        from .inserter import ConsoleSink, PasteInserter
        from .pipeline import DictationEngine
        from .textproc import build_processors
        from .transcriber import WhisperTranscriber
        from .vad import create_vad
        from .win32.clipboard import WindowsClipboard
        from .win32.keys import KeySender, parse_shortcut

        cfg = self.cfg
        spec = HotkeySpec.parse(cfg.hotkey.combo)
        paste_vks = parse_shortcut(cfg.output.paste_shortcut)
        keys = KeySender()

        self._set_state("loading", "モデル読み込み中…")
        transcriber = WhisperTranscriber(cfg)

        # 物理キーの状態は tracker（フック）で把握する。コールバックは controller へ転送。
        holder = {}
        tracker = HotkeyTracker(
            spec,
            on_press=lambda: holder["c"].on_press(),
            on_release=lambda: holder["c"].on_release(),
            on_cancel=lambda: holder["c"].on_cancel(),
            cancel_window_s=cfg.hotkey.cancel_if_other_key_within_ms / 1000.0,
            suppress_non_modifiers=cfg.hotkey.suppress_non_modifier_keys,
            os_key_is_down=keys.is_down,
        )

        def hotkey_key_is_down(vk: int) -> bool:
            # フックで握りつぶすキー（f13 など）は OS のキー状態に反映されないので、
            # フックで見た状態を使う。修飾キーは OS の状態（取りこぼしに強い）を使う。
            if vk in tracker.os_state_unreliable_vks:
                return tracker.is_down(vk)
            return keys.is_down(vk)

        inserter = None
        if not self.dry_run:
            self.inserter = PasteInserter(
                cfg.output, WindowsClipboard(), keys, paste_vks,
                physically_down=tracker.is_down, log_transcripts=cfg.logging.log_transcripts,
            )
            self.inserter.start()
            inserter = self.inserter

        if cfg.output.mode == "popup":
            # 話している間はポップアップに表示し、認識が終わったら全文をまとめて入力する
            from .popup import PopupSink
            from .win32 import caret, popup_window

            self.popup_view = popup_window.PopupWindow(cfg.popup)
            locate = caret.find_caret if cfg.popup.position == "caret" else (lambda: None)
            self.popup = PopupSink(self.popup_view, inserter, locate, max_chars=cfg.popup.max_chars,
                                   log_transcripts=cfg.logging.log_transcripts)
            sink = self.popup
        else:
            sink = inserter if inserter is not None else ConsoleSink()

        self.engine = DictationEngine(
            cfg, transcriber, sink, create_vad(cfg.vad), processors=build_processors(cfg),
            on_state=lambda st: self._set_state(st, self._detail(transcriber)),
        )
        self.engine.start()
        self.recorder = MicrophoneRecorder(cfg.audio, on_frame=self.engine.feed)
        if cfg.audio.keep_stream_open:
            self.recorder.open_persistent()

        popup = self.popup
        self.controller = RecordingController(
            cfg, self.engine, self.recorder, self.feedback, spec,
            tap_mask=keys.tap_mask, key_is_down=hotkey_key_is_down, force_release=tracker.force_release,
            on_error=self._on_error,
            on_session_start=popup.begin if popup else None,
            on_session_stop=popup.recording_stopped if popup else None,
            on_session_cancelled=popup.forget if popup else None,
            on_user_cancel=self._cancel_session if popup else None,
        )
        holder["c"] = self.controller
        self.controller.start()

        from .hotkey import VK_ESCAPE

        # Esc をホットキーに使っている場合は、Esc での取り消しは使わない
        use_esc = popup is not None and VK_ESCAPE not in spec.all_vks
        self.hook = WindowsKeyboardHook(tracker, intercept=self._intercept_key if use_esc else None)
        self.hook.start()
        self._set_state("idle", self._detail(transcriber))
        if popup:
            log.info("準備完了: 「%s」を押しながら話すとポップアップに表示され、離すと入力されます（Esc で取り消し）",
                     cfg.hotkey.combo)
        else:
            log.info("準備完了: 「%s」を押している間、話した内容が入力されます", cfg.hotkey.combo)

    # --- ポップアップ表示中の Esc ------------------------------------------
    ESC_REPEAT_GAP = 1.0  # これより間が空いたら、押しっぱなしの続きではなく新しい Esc とみなす

    def _intercept_key(self, vk: int, down: bool) -> bool:
        """キーボードフックのスレッドで呼ばれる。True なら Esc を他のアプリに渡さない。

        フックが遅いと Windows が Esc をそのままアプリに渡したりフックを外したりするので、
        ここでは判定とキューへの受け渡しだけを行い、取り消し処理は録音制御のスレッドで行う。
        """
        from .hotkey import VK_ESCAPE

        if vk != VK_ESCAPE or self.popup is None or self.controller is None:
            return False
        now = time.monotonic()
        if down:
            if self._esc_swallowed_at and now - self._esc_swallowed_at < self.ESC_REPEAT_GAP:
                self._esc_swallowed_at = now
                return True  # 押しっぱなしのキーリピート
            self._esc_swallowed_at = 0.0  # 解放を取りこぼしていた場合はここで仕切り直す
            sid = self.popup.current_session
            if sid is not None and self.popup.active:
                self._esc_swallowed_at = now
                self.controller.cancel_by_user(sid)
                return True
            return False
        if self._esc_swallowed_at:
            self._esc_swallowed_at = 0.0
            return True
        return False

    def _cancel_session(self, sid: int) -> None:
        """Esc の取り消しの後始末（録音制御のスレッドで呼ばれる）。"""
        if self.popup is not None and self.popup.cancel(sid) is None:
            return
        if self.engine is not None:
            self.engine.cancel(sid)  # 認識待ちの文節も捨てる
        self.feedback.play("cancel")

    @staticmethod
    def _detail(transcriber) -> str:
        from pathlib import Path

        return f"{Path(transcriber.model_path).name} ({transcriber.device})"

    # --- 実行・終了 ----------------------------------------------------
    def run(self) -> int:
        if sys.platform == "win32":
            from .win32.popup_window import set_process_dpi_aware

            set_process_dpi_aware()  # ウィンドウを作る前に（座標を物理ピクセルでそろえる）
        if self.use_tray:
            try:
                from .tray import TrayIcon

                log_dir = str(self.cfg.resolve_path(self.cfg.logging.dir)) if self.cfg.logging.dir else None
                self.tray = TrayIcon(
                    self.cfg.hotkey.combo,
                    sounds_enabled=lambda: self.feedback.enabled,
                    toggle_sounds=self._toggle_sounds,
                    log_dir=log_dir,
                    config_path=str(self.cfg.source_path) if self.cfg.source_path else None,
                )
            except Exception as e:  # noqa: BLE001
                log.warning("タスクトレイを使えないため、コンソールで動作します: %s", e)
                self.tray = None
        if self.tray is not None:
            # 「終了」はトレイのメッセージループを止めるだけ。後片付けはループを抜けた後にここで行う
            self.tray.run(setup=lambda: threading.Thread(target=self._setup, daemon=True).start())
            self.shutdown()
            return 0
        self._setup()
        try:
            while not self._stopped.wait(0.5):
                pass
        except KeyboardInterrupt:
            log.info("Ctrl+C で終了します")
        self.shutdown()
        return 0

    def _toggle_sounds(self) -> None:
        self.feedback.enabled = not self.feedback.enabled
        log.info("フィードバック音: %s", "オン" if self.feedback.enabled else "オフ")

    def shutdown(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()
        log.info("終了処理中…")
        if self.tray is not None:
            self.tray.stop()
        for name, fn in (
            ("hook", lambda: self.hook and self.hook.stop()),
            ("controller", lambda: self.controller and self.controller.stop()),
            ("recorder", lambda: self.recorder and self.recorder.close()),
            ("engine", lambda: self.engine and (self.engine.wait_idle(10.0), self.engine.stop())),
            ("inserter", lambda: self.inserter and self.inserter.close()),
            ("popup", lambda: self.popup_view and self.popup_view.close()),
        ):
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("%s の停止でエラー", name)


def ensure_windows() -> None:
    if sys.platform != "win32":
        raise SystemExit(
            "yapper の常駐モードは Windows 専用です。他の OS では `python -m yapper simulate <音声ファイル>` で"
            "認識部分だけ試せます。"
        )
