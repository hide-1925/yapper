import threading
import time

import numpy as np

from yapper.pipeline import TextChunk
from yapper.popup import STATUS_EMPTY, STATUS_LISTENING, STATUS_TRANSCRIBING, PopupSink, Rect, place_popup, tail_text
from yapper.segmenter import Segment
from yapper.transcriber import TranscriptResult

WORK = Rect(0, 0, 1920, 1040)


def test_place_below_caret():
    assert place_popup(Rect(300, 400, 302, 420), (500, 120), WORK, gap=6) == (300, 426)


def test_place_above_when_no_room_below():
    assert place_popup(Rect(300, 980, 302, 1000), (500, 120), WORK, gap=6) == (300, 980 - 6 - 120)


def test_clamped_to_screen_edges():
    x, y = place_popup(Rect(1800, 100, 1802, 120), (500, 120), WORK, gap=6)
    assert x == 1920 - 500 and y == 126
    x, y = place_popup(Rect(-50, 100, -48, 120), (500, 120), WORK, gap=6)
    assert x == 0
    # 上下どちらにも入らない高さなら画面内に収める
    x, y = place_popup(Rect(300, 500, 302, 520), (500, 1000), WORK, gap=6)
    assert 0 <= y and y + 1000 <= 1040


def test_place_on_secondary_monitor():
    work2 = Rect(1920, 0, 3840, 1080)
    assert place_popup(Rect(2000, 300, 2002, 320), (400, 100), work2, gap=6) == (2000, 326)


def test_tail_text():
    assert tail_text("abc", 5) == "abc"
    assert tail_text("abcdefgh", 3) == "…fgh"
    assert tail_text("abcdefgh", 0) == "abcdefgh"


class View:
    def __init__(self):
        self.events = []
        self.shown = threading.Event()

    def present(self, anchor, status, text):
        self.events.append(("present", anchor, status, text))
        self.shown.set()

    def update(self, status, text):
        self.events.append(("update", status, text))

    def hide(self):
        self.events.append(("hide",))


class Inserter:
    def __init__(self):
        self.chunks = []

    def emit(self, chunk):
        self.chunks.append(chunk)


def chunk(sid, i, text):
    seg = Segment(sid, i, np.zeros(10, dtype=np.float32), 0.0, 1.0, "silence", 10)
    return TextChunk(sid, i, text, seg, TranscriptResult(text, text, 0.1, 1.0), time.monotonic())


def make(locate=lambda: Rect(1, 2, 3, 4), **kw):
    view, ins = View(), Inserter()
    return PopupSink(view, ins, locate, **kw), view, ins


def test_flow_inserts_whole_text_once_at_end():
    sink, view, ins = make()
    sink.begin(1)
    assert view.shown.wait(1)
    assert view.events[0] == ("present", Rect(1, 2, 3, 4), STATUS_LISTENING, "")
    assert sink.active
    sink.emit(chunk(1, 0, "こんにちは。"))
    sink.emit(chunk(1, 1, "元気です。"))
    assert view.events[-1] == ("update", STATUS_LISTENING, "こんにちは。元気です。")
    sink.recording_stopped(1)
    assert view.events[-1] == ("update", STATUS_TRANSCRIBING, "こんにちは。元気です。")
    assert ins.chunks == []  # 終わるまでは入力しない
    sink.end_session(1)
    assert [c.text for c in ins.chunks] == ["こんにちは。元気です。"]
    assert view.events[-1] == ("hide",)
    assert not sink.active


def test_cancel_inserts_nothing():
    sink, view, ins = make()
    sink.begin(1)
    view.shown.wait(1)
    sink.emit(chunk(1, 0, "消す文。"))
    assert sink.cancel() == 1
    assert view.events[-1] == ("hide",)
    sink.emit(chunk(1, 1, "遅れて届いた文。"))
    sink.end_session(1)
    assert ins.chunks == []
    assert sink.cancel() is None  # 表示中のものが無ければ何もしない


def test_forget_after_pipeline_cancel():
    sink, view, ins = make()
    sink.begin(3)
    view.shown.wait(1)
    sink.forget(3)
    assert not sink.active
    assert view.events[-1] == ("hide",)


def test_empty_result_shows_message_then_hides():
    sink, view, ins = make(empty_hold_s=0.05)
    sink.begin(1)
    view.shown.wait(1)
    sink.recording_stopped(1)
    sink.end_session(1)
    assert ("update", STATUS_EMPTY, "") in view.events
    assert not sink.active  # 取り消すものが無いので Esc は横取りしない
    time.sleep(0.2)
    assert view.events[-1] == ("hide",)
    assert ins.chunks == []


def test_slow_locate_does_not_show_finished_session():
    gate = threading.Event()

    def slow_locate():
        gate.wait(1)
        return None

    sink, view, ins = make(locate=slow_locate)
    sink.begin(1)
    sink.emit(chunk(1, 0, "速い。"))
    sink.end_session(1)  # 位置を調べている間に終わった
    gate.set()
    time.sleep(0.1)
    assert all(e[0] != "present" for e in view.events)
    assert [c.text for c in ins.chunks] == ["速い。"]


def test_new_session_replaces_display_and_old_one_still_inserts():
    sink, view, ins = make()
    sink.begin(1)
    view.shown.wait(1)
    sink.emit(chunk(1, 0, "前の文。"))
    sink.recording_stopped(1)
    view.shown.clear()
    sink.begin(2)  # 前の認識が終わる前に次を話し始めた
    view.shown.wait(1)
    sink.emit(chunk(2, 0, "次の文。"))
    sink.end_session(1)
    assert [c.text for c in ins.chunks] == ["前の文。"]
    assert sink.current_session == 2  # 表示は新しいほうのまま
    assert view.events[-1] == ("update", STATUS_LISTENING, "次の文。")


def test_long_text_is_tail_trimmed_for_display_only():
    sink, view, ins = make(max_chars=5)
    sink.begin(1)
    view.shown.wait(1)
    sink.emit(chunk(1, 0, "あいうえおかきくけこ"))
    assert view.events[-1] == ("update", STATUS_LISTENING, "…かきくけこ")
    sink.end_session(1)
    assert ins.chunks[0].text == "あいうえおかきくけこ"
