"""App の結線を、Windows 固有部品（フック・SendInput・クリップボード・マイク）を偽物に差し替えて通しで確認する。"""

import threading
import time

import pytest

import yapper.audio
import yapper.hotkey
import yapper.transcriber
import yapper.vad
import yapper.win32.caret
import yapper.win32.clipboard
import yapper.win32.popup_window
import yapper.win32.keys
from yapper.app import App
from yapper.config import config_from_dict
from yapper.hotkey import VK_LCONTROL, VK_LWIN

from conftest import FakeTranscriber, LevelVAD, silence_frames, tone_frames


class FakeClipboard:
    def __init__(self):
        self.content = "ユーザーの元のクリップボード"
        self.seq = 1

    def sequence_number(self):
        return self.seq

    def snapshot(self):
        return self.content

    def set_text(self, text, exclude_from_history=True):
        self.content = text
        self.seq += 1
        return self.seq

    def restore(self, snap, exclude_from_history=True):
        self.content = snap
        self.seq += 1


class FakeKeySender:
    instances = []

    def __init__(self):
        self.document = ""
        self.masks = 0
        self.held_at_paste = []
        FakeKeySender.instances.append(self)

    def is_down(self, vk):
        return vk in self.tracker.pressed

    def tap_mask(self):
        self.masks += 1

    def paste(self, paste_vks, release_held=True, physically_down=None):
        self.held_at_paste.append(sorted(vk for vk in (VK_LCONTROL, VK_LWIN) if physically_down(vk)))
        self.document += self.clipboard.content  # 貼り付け先アプリがすぐ読む
        return []

    def release_if_not_held(self, vks, physically_down):
        pass


class FakeHook:
    instances = []

    def __init__(self, tracker, intercept=None):
        self.tracker = tracker
        self.intercept = intercept
        FakeHook.instances.append(self)

    def start(self):
        pass

    def stop(self):
        pass


class FakeRecorder:
    script = []

    def __init__(self, cfg, on_frame):
        self.on_frame = on_frame
        self._thread = None
        self._stop = threading.Event()

    def start(self):
        self._stop.clear()

        def feed():
            for f in self.script:
                if self._stop.is_set():
                    return
                self.on_frame(f)
                time.sleep(0.002)

        self._thread = threading.Thread(target=feed, daemon=True)
        self._thread.start()

    def stop(self):
        self._thread.join()  # 用意した音声を最後まで流してから止める

    def open_persistent(self):
        pass

    def close(self):
        self._stop.set()


class FakeWhisper(FakeTranscriber):
    def __init__(self, cfg):
        super().__init__(texts=["一つ目の文です。", "二つ目の文です。"])
        self.model_path = "/models/faster-whisper-fake"
        self.device = "cpu"


@pytest.fixture
def patched(monkeypatch):
    clip = FakeClipboard()
    monkeypatch.setattr(yapper.win32.clipboard, "WindowsClipboard", lambda: clip)
    monkeypatch.setattr(yapper.win32.keys, "KeySender", FakeKeySender)
    monkeypatch.setattr(yapper.hotkey, "WindowsKeyboardHook", FakeHook)
    monkeypatch.setattr(yapper.audio, "MicrophoneRecorder", FakeRecorder)
    monkeypatch.setattr(yapper.transcriber, "WhisperTranscriber", FakeWhisper)
    monkeypatch.setattr(yapper.vad, "create_vad", lambda cfg: LevelVAD())
    FakeKeySender.instances.clear()
    FakeHook.instances.clear()
    return clip


def test_hotkey_to_paste_end_to_end(patched):
    clip = patched
    cfg = config_from_dict({
        "logging": {"dir": ""},
        "feedback": {"sounds": False},
        "audio": {"tail_ms": 50},
        "output": {"restore_delay_ms": 50, "mode": "direct"},
    })
    FakeRecorder.script = silence_frames(0.2) + tone_frames(1.0) + silence_frames(0.8) + tone_frames(1.0) + silence_frames(0.3)
    app = App(cfg, use_tray=False)
    app._build()
    keys = FakeKeySender.instances[0]
    tracker = FakeHook.instances[0].tracker
    keys.tracker = tracker
    keys.clipboard = clip

    # Ctrl+Win を押す → 録音開始。押している間に 1 文目が貼られる
    tracker.handle(VK_LCONTROL, True)
    tracker.handle(VK_LWIN, True)
    deadline = time.monotonic() + 5
    while "一つ目" not in keys.document and time.monotonic() < deadline:
        time.sleep(0.01)
    assert keys.document == "一つ目の文です。"
    assert keys.held_at_paste[0] == sorted([VK_LCONTROL, VK_LWIN])  # 押したまま貼り付けた
    assert keys.masks == 1  # スタートメニュー抑止
    assert app.engine.state == "recording"

    time.sleep(0.3)
    tracker.handle(VK_LWIN, False)
    tracker.handle(VK_LCONTROL, False)
    assert app.engine.wait_idle(5.0)
    assert app.inserter.wait_empty(5.0)
    time.sleep(0.2)
    assert keys.document == "一つ目の文です。二つ目の文です。"
    assert clip.content == "ユーザーの元のクリップボード"
    app.shutdown()


def test_non_modifier_hotkey_is_not_cut_by_watchdog(patched, monkeypatch):
    """F13 のようにフックで握りつぶすキーは OS のキー状態に出ない。それでも録音が切れないこと。"""
    clip = patched
    monkeypatch.setattr(FakeKeySender, "is_down", lambda self, vk: False)  # OS は F13 の押下を知らない
    cfg = config_from_dict({
        "logging": {"dir": ""}, "feedback": {"sounds": False}, "hotkey": {"combo": "f13"},
        "audio": {"tail_ms": 50}, "output": {"restore_delay_ms": 50, "mode": "direct"},
    })
    FakeRecorder.script = silence_frames(0.2)
    app = App(cfg, use_tray=False)
    app._build()
    keys = FakeKeySender.instances[0]
    tracker = FakeHook.instances[0].tracker
    keys.tracker, keys.clipboard = tracker, clip
    assert tracker.handle(0x7C, True) is True  # F13 は他のアプリに渡さない
    time.sleep(1.2)  # ウォッチドッグの判定（0.25 秒 × 2 回）を何度も跨ぐ
    assert app.engine.state == "recording"
    assert app.controller.state == "recording"
    tracker.handle(0x7C, False)
    assert app.engine.wait_idle(5.0)
    app.shutdown()


class FakePopupView:
    instances = []

    def __init__(self, cfg):
        self.events = []
        self.visible = False
        self.text = ""
        self.status = ""
        FakePopupView.instances.append(self)

    def present(self, anchor, status, text):
        self.events.append(("present", anchor, status, text))
        self.visible, self.status, self.text = True, status, text

    def update(self, status, text):
        self.events.append(("update", status, text))
        self.status, self.text = status, text

    def hide(self):
        self.events.append(("hide",))
        self.visible = False

    def close(self):
        pass


def _popup_app(patched, monkeypatch, script):
    from yapper.popup import Rect

    FakePopupView.instances.clear()
    monkeypatch.setattr(yapper.win32.popup_window, "PopupWindow", FakePopupView)
    monkeypatch.setattr(yapper.win32.caret, "find_caret", lambda: Rect(100, 200, 102, 220))
    cfg = config_from_dict({
        "logging": {"dir": ""}, "feedback": {"sounds": False},
        "audio": {"tail_ms": 50}, "output": {"restore_delay_ms": 50},  # 既定の mode は popup
    })
    FakeRecorder.script = script
    app = App(cfg, use_tray=False)
    app._build()
    keys = FakeKeySender.instances[0]
    tracker = FakeHook.instances[0].tracker
    keys.tracker, keys.clipboard = tracker, patched
    return app, keys, tracker, FakePopupView.instances[0]


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_popup_shows_text_while_speaking_and_inserts_all_on_release(patched, monkeypatch):
    script = silence_frames(0.2) + tone_frames(1.0) + silence_frames(0.8) + tone_frames(1.0) + silence_frames(0.3)
    app, keys, tracker, view = _popup_app(patched, monkeypatch, script)
    tracker.handle(VK_LCONTROL, True)
    tracker.handle(VK_LWIN, True)
    # 押している間: ポップアップに 1 文目が出るが、入力欄にはまだ何も入らない
    assert _wait(lambda: view.text == "一つ目の文です。")
    assert view.visible
    assert view.events[0][0] == "present" and view.events[0][1].left == 100  # 文字カーソルの位置に出す
    assert keys.document == ""
    time.sleep(0.3)
    tracker.handle(VK_LWIN, False)
    tracker.handle(VK_LCONTROL, False)
    # 離した後: 全文がまとめて 1 回で入力され、ポップアップは消える
    assert _wait(lambda: keys.document == "一つ目の文です。二つ目の文です。")
    assert len(keys.held_at_paste) == 1 and keys.held_at_paste[0] == []  # キーを離してから貼る
    assert not view.visible
    assert ("update", "transcribing", "一つ目の文です。") in view.events
    assert app.engine.wait_idle(5.0)
    assert app.inserter.wait_empty(5.0)
    time.sleep(0.2)
    assert patched.content == "ユーザーの元のクリップボード"
    app.shutdown()


def test_escape_cancels_while_recording(patched, monkeypatch):
    from yapper.hotkey import VK_ESCAPE

    script = silence_frames(0.2) + tone_frames(1.0) + silence_frames(0.8) + tone_frames(1.0) + silence_frames(0.3)
    app, keys, tracker, view = _popup_app(patched, monkeypatch, script)
    hook = FakeHook.instances[0]
    tracker.handle(VK_LCONTROL, True)
    tracker.handle(VK_LWIN, True)
    assert _wait(lambda: view.text == "一つ目の文です。")
    # Esc は握りつぶされ（アプリに届かない）、録音が取り消される
    assert app._intercept_key(VK_ESCAPE, True) is True
    assert app._intercept_key(VK_ESCAPE, True) is True  # 押しっぱなしのリピートも握りつぶす
    assert app._intercept_key(VK_ESCAPE, False) is True
    assert _wait(lambda: not view.visible)
    assert _wait(lambda: app.controller.state == "idle")
    tracker.handle(VK_LWIN, False)
    tracker.handle(VK_LCONTROL, False)
    assert app.engine.wait_idle(5.0)
    time.sleep(0.2)
    assert keys.document == ""  # 何も入力されない
    assert patched.content == "ユーザーの元のクリップボード"
    # ポップアップが出ていないときの Esc は素通し
    assert app._intercept_key(VK_ESCAPE, True) is False
    assert hook.intercept is not None
    app.shutdown()


def test_escape_after_release_cancels_pending_text(patched, monkeypatch):
    from yapper.hotkey import VK_ESCAPE

    class SlowWhisper(FakeWhisper):
        def __init__(self, cfg):
            super().__init__(cfg)
            self.delay = 0.6

    monkeypatch.setattr(yapper.transcriber, "WhisperTranscriber", SlowWhisper)
    script = silence_frames(0.2) + tone_frames(1.0) + silence_frames(0.1)
    app, keys, tracker, view = _popup_app(patched, monkeypatch, script)
    tracker.handle(VK_LCONTROL, True)
    tracker.handle(VK_LWIN, True)
    time.sleep(0.4)
    tracker.handle(VK_LWIN, False)
    tracker.handle(VK_LCONTROL, False)
    assert _wait(lambda: view.status == "transcribing")
    assert app._intercept_key(VK_ESCAPE, True) is True  # 認識待ちの間に Esc
    app._intercept_key(VK_ESCAPE, False)
    assert app.engine.wait_idle(5.0)
    time.sleep(0.3)
    assert keys.document == ""
    assert app.popup.inserted == []
    app.shutdown()


def test_stale_escape_state_does_not_swallow_later_escape(patched, monkeypatch):
    from yapper.hotkey import VK_ESCAPE

    app, keys, tracker, view = _popup_app(patched, monkeypatch, silence_frames(0.2))
    app._esc_swallowed_at = time.monotonic() - 5  # 解放を取りこぼしたまま時間が経った
    assert app._intercept_key(VK_ESCAPE, True) is False  # ポップアップが無いので普通の Esc として通す
    app.shutdown()


def test_escape_in_hotkey_disables_escape_cancel(patched, monkeypatch):
    from yapper.popup import Rect

    monkeypatch.setattr(yapper.win32.popup_window, "PopupWindow", FakePopupView)
    monkeypatch.setattr(yapper.win32.caret, "find_caret", lambda: Rect(0, 0, 1, 1))
    cfg = config_from_dict({"logging": {"dir": ""}, "feedback": {"sounds": False}, "hotkey": {"combo": "ctrl+esc"}})
    FakeRecorder.script = silence_frames(0.1)
    app = App(cfg, use_tray=False)
    app._build()
    assert FakeHook.instances[-1].intercept is None
    app.shutdown()
