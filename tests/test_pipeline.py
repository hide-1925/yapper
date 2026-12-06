import threading
import time

from yapper.config import config_from_dict
from yapper.inserter import ConsoleSink
from yapper.pipeline import DictationEngine

from conftest import FakeTranscriber, LevelVAD, silence_frames, tone_frames


class RecordingSink(ConsoleSink):
    def __init__(self):
        import io

        super().__init__(stream=io.StringIO())
        self.event = threading.Event()

    def emit(self, chunk):
        super().emit(chunk)
        self.event.set()


def make_engine(cfg=None, transcriber=None, states=None):
    cfg = cfg or config_from_dict({"logging": {"dir": ""}})
    sink = RecordingSink()
    tr = transcriber or FakeTranscriber()
    eng = DictationEngine(cfg, tr, sink, LevelVAD(), on_state=(states.append if states is not None else None))
    eng.start()
    return eng, sink, tr


def test_text_is_emitted_while_still_recording():
    eng, sink, tr = make_engine()
    eng.begin_session()
    for f in silence_frames(0.3) + tone_frames(1.0) + silence_frames(0.8):
        eng.feed(f)
    # まだ end_session していない（キーを押したまま）のに 1 文節目が出る
    assert sink.event.wait(5.0), "録音中に文節が確定しなかった"
    assert eng.state == "recording"
    assert sink.chunks[0].text == "文0。"
    for f in tone_frames(1.0) + silence_frames(0.2):
        eng.feed(f)
    eng.end_session()
    assert eng.wait_idle(5.0)
    assert [c.text for c in sink.chunks] == ["文0。", "文1。"]
    assert [c.segment.reason for c in sink.chunks] == ["silence", "release"]
    assert sink.ended == [1]
    eng.stop()


def test_previous_text_is_passed_as_context_and_joiner_applied():
    cfg = config_from_dict({"logging": {"dir": ""}, "asr": {"language": "en"}})
    eng, sink, tr = make_engine(cfg, FakeTranscriber(texts=["Hello.", "World."]))
    eng.begin_session()
    for f in tone_frames(0.6) + silence_frames(0.7) + tone_frames(0.6) + silence_frames(0.7):
        eng.feed(f)
    eng.end_session()
    assert eng.wait_idle(5.0)
    assert [c.text for c in sink.chunks] == ["Hello.", " World."]
    assert tr.calls[0][1] == "" and tr.calls[1][1] == "Hello."
    eng.stop()


def test_cancel_discards_everything():
    eng, sink, tr = make_engine(transcriber=FakeTranscriber(delay=0.05))
    eng.begin_session()
    for f in tone_frames(1.0):
        eng.feed(f)
    eng.end_session(cancel=True)
    assert eng.wait_idle(5.0)
    assert sink.chunks == [] and sink.ended == []
    eng.stop()


def test_empty_results_are_dropped():
    eng, sink, tr = make_engine(transcriber=FakeTranscriber(texts=["", "残る。"]))
    eng.begin_session()
    for f in tone_frames(0.6) + silence_frames(0.7) + tone_frames(0.6) + silence_frames(0.7):
        eng.feed(f)
    eng.end_session()
    assert eng.wait_idle(5.0)
    assert [c.text for c in sink.chunks] == ["残る。"]
    eng.stop()


def test_state_transitions():
    states = []
    eng, sink, tr = make_engine(transcriber=FakeTranscriber(delay=0.2), states=states)
    eng.begin_session()
    for f in tone_frames(0.6):
        eng.feed(f)
    eng.end_session()
    assert eng.wait_idle(5.0)
    time.sleep(0.05)
    assert states == ["recording", "transcribing", "idle"]
    eng.stop()


def test_thirty_seconds_of_speech_nothing_lost():
    """30 秒の連続した発話（短い間あり）でも全文節が順番どおり出る。"""
    eng, sink, tr = make_engine(transcriber=FakeTranscriber(delay=0.01))
    eng.begin_session()
    total = 0.0
    n_utt = 0
    while total < 30.0:
        for f in tone_frames(2.4) + silence_frames(0.6):
            eng.feed(f)
        total += 3.0
        n_utt += 1
    eng.end_session()
    assert eng.wait_idle(10.0)
    assert len(sink.chunks) == n_utt
    assert [c.text for c in sink.chunks] == [f"文{i}。" for i in range(n_utt)]
    assert [c.index for c in sink.chunks] == list(range(n_utt))
    eng.stop()


def test_sessions_do_not_mix():
    eng, sink, tr = make_engine(transcriber=FakeTranscriber(delay=0.05))
    for _ in range(3):
        eng.begin_session()
        for f in tone_frames(0.5) + silence_frames(0.1):
            eng.feed(f)
        eng.end_session()
    assert eng.wait_idle(5.0)
    assert [c.session_id for c in sink.chunks] == [1, 2, 3]
    assert sink.ended == [1, 2, 3]
    eng.stop()


def test_cancel_after_release_skips_pending_segments():
    eng, sink, tr = make_engine(transcriber=FakeTranscriber(delay=0.3))
    sid = eng.begin_session()
    for f in tone_frames(0.6) + silence_frames(0.7) + tone_frames(0.6) + silence_frames(0.7):
        eng.feed(f)
    eng.end_session()
    time.sleep(0.05)
    eng.cancel(sid)  # 1 文節目の認識中に取り消し
    assert eng.wait_idle(5.0)
    assert len(tr.calls) <= 1
    assert sink.chunks == [] or len(sink.chunks) <= 1
    assert sink.ended == [sid]  # 出力先には終了が伝わる（出力先が取り消しを処理する）
    eng.stop()
