import threading
import time

import numpy as np

from yapper.config import OutputConfig
from yapper.inserter import PasteInserter
from yapper.pipeline import TextChunk
from yapper.segmenter import Segment
from yapper.transcriber import TranscriptResult


class FakeClipboard:
    def __init__(self, content=("text", "元の内容")):
        self.content = content
        self.seq = 100
        self.snapshots = 0
        self.history_flags = []
        self.lock = threading.Lock()

    def sequence_number(self):
        return self.seq

    def snapshot(self):
        self.snapshots += 1
        return self.content

    def set_text(self, text, exclude_from_history=True):
        with self.lock:
            self.content = ("text", text)
            self.seq += 1
            self.history_flags.append(exclude_from_history)
            return self.seq

    def restore(self, snap, exclude_from_history=True):
        with self.lock:
            self.content = snap
            self.seq += 1

    def user_copies(self, text):
        with self.lock:
            self.content = ("text", text)
            self.seq += 1


class FakeApp:
    """Ctrl+V を受けると read_delay 後にクリップボードを読んで本文に足すアプリ。"""

    def __init__(self, clipboard, read_delay=0.0):
        self.cb = clipboard
        self.read_delay = read_delay
        self.document = ""
        self.paste_calls = []
        self._threads = []

    def paste(self, paste_vks, release_held=True, physically_down=None):
        self.paste_calls.append((list(paste_vks), release_held))

        def read():
            time.sleep(self.read_delay)
            kind, value = self.cb.content
            self.document += value

        if self.read_delay:
            t = threading.Thread(target=read)
            t.start()
            self._threads.append(t)
        else:
            read()
        return []

    def release_if_not_held(self, vks, physically_down):
        pass

    def join(self):
        for t in self._threads:
            t.join()


def chunk(i, text, sid=1):
    seg = Segment(sid, i, np.zeros(10, dtype=np.float32), 0.0, 1.0, "silence", 10, cut_at=time.monotonic())
    return TextChunk(sid, i, text, seg, TranscriptResult(text, text, 0.1, 1.0), time.monotonic())


def make(cb, app, **kw):
    cfg = OutputConfig(restore_delay_ms=kw.pop("delay_ms", 80), **kw)
    ins = PasteInserter(cfg, cb, app, paste_vks=[0xA2, 0x56])
    ins.start()
    return ins


def test_paste_and_restore():
    cb = FakeClipboard()
    app = FakeApp(cb)
    ins = make(cb, app)
    ins.emit(chunk(0, "こんにちは。"))
    ins.close()
    assert app.document == "こんにちは。"
    assert cb.content == ("text", "元の内容")
    assert cb.history_flags == [True]
    assert ins.restores == 1


def test_consecutive_chunks_keep_order_and_snapshot_only_once():
    cb = FakeClipboard()
    app = FakeApp(cb)
    ins = make(cb, app, delay_ms=100)
    for i in range(5):
        ins.emit(chunk(i, f"文{i}。"))
        time.sleep(0.03)
    ins.close()
    assert app.document == "文0。文1。文2。文3。文4。"
    assert cb.snapshots == 1  # 自分が書いたテキストを退避してしまわない
    assert cb.content == ("text", "元の内容")


def test_slow_app_still_gets_right_text_when_within_delay():
    cb = FakeClipboard()
    app = FakeApp(cb, read_delay=0.05)
    ins = make(cb, app, delay_ms=150)
    ins.emit(chunk(0, "一つ目。"))
    time.sleep(0.01)
    ins.emit(chunk(1, "二つ目。"))
    time.sleep(0.4)
    ins.emit(chunk(2, "三つ目。"))
    ins.close()
    app.join()
    assert app.document == "一つ目。二つ目。三つ目。"
    assert cb.content == ("text", "元の内容")


def test_no_restore_if_user_changed_clipboard():
    cb = FakeClipboard()

    class App(FakeApp):
        def paste(self, *a, **k):
            r = super().paste(*a, **k)
            cb.user_copies("ユーザーがコピー")
            return r

    app = App(cb)
    ins = make(cb, app)
    ins.emit(chunk(0, "テスト"))
    ins.close()
    assert cb.content == ("text", "ユーザーがコピー")
    assert ins.restore_skipped == 1


def test_restore_disabled():
    cb = FakeClipboard()
    app = FakeApp(cb)
    ins = make(cb, app, restore_clipboard=False)
    ins.emit(chunk(0, "残す"))
    ins.close()
    assert cb.content == ("text", "残す")
    assert cb.snapshots == 0


def test_failure_does_not_stop_worker():
    cb = FakeClipboard()
    app = FakeApp(cb)
    calls = {"n": 0}
    orig = cb.set_text

    def flaky(text, exclude_from_history=True):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("clipboard busy")
        return orig(text, exclude_from_history)

    cb.set_text = flaky
    ins = make(cb, app)
    ins.emit(chunk(0, "失敗"))
    time.sleep(0.2)
    ins.emit(chunk(1, "成功"))
    ins.close()
    assert app.document == "成功"
    assert ins.failures == 1
    assert cb.content == ("text", "元の内容")
