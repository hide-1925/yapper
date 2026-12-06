import time

from yapper.app import RecordingController
from yapper.config import config_from_dict
from yapper.hotkey import HotkeySpec


class FakeRecorder:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def start(self):
        if self.fail:
            raise RuntimeError("no mic")
        self.calls.append("start")

    def stop(self):
        self.calls.append("stop")


class FakeEngine:
    def __init__(self):
        self.calls = []

    def begin_session(self):
        self.calls.append("begin")
        return 1

    def end_session(self, cancel=False):
        self.calls.append(("end", cancel))


class FakeFeedback:
    def __init__(self):
        self.sounds = []

    def play(self, name):
        self.sounds.append(name)


def make(**kw):
    cfg = config_from_dict({"logging": {"dir": ""}, "audio": {"tail_ms": 100}, "hotkey": {"min_hold_ms": 150}})
    rec, eng, fb = FakeRecorder(kw.pop("fail", False)), FakeEngine(), FakeFeedback()
    masks = []
    c = RecordingController(cfg, eng, rec, fb, HotkeySpec.parse(kw.pop("combo", "ctrl+win")),
                            tap_mask=lambda: masks.append(1), **kw)
    c.start()
    return c, rec, eng, fb, masks


def wait_for(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_press_release_with_tail():
    c, rec, eng, fb, masks = make()
    c.on_press()
    assert wait_for(lambda: rec.calls == ["start"])
    assert masks == [1]  # Win を含むのでスタートメニュー抑止のマスクキー
    time.sleep(0.2)
    c.on_release()
    time.sleep(0.03)
    assert rec.calls == ["start"]  # tail_ms の間は録音を続ける
    assert wait_for(lambda: rec.calls == ["start", "stop"])
    assert eng.calls == ["begin", ("end", False)]
    assert fb.sounds == ["start", "stop"]
    c.stop()


def test_short_press_is_cancelled():
    c, rec, eng, fb, _ = make()
    c.on_press()
    time.sleep(0.05)
    c.on_release()
    assert wait_for(lambda: eng.calls == ["begin", ("end", True)])
    c.stop()


def test_cancel_event():
    c, rec, eng, fb, _ = make()
    c.on_press()
    c.on_cancel()
    assert wait_for(lambda: eng.calls == ["begin", ("end", True)])
    assert rec.calls == ["start", "stop"]
    c.stop()


def test_press_during_tail_starts_new_session():
    c, rec, eng, fb, _ = make()
    c.on_press()
    time.sleep(0.2)
    c.on_release()
    c.on_press()
    assert wait_for(lambda: eng.calls == ["begin", ("end", False), "begin"])
    c.stop()
    assert eng.calls[-1] == ("end", True)  # 終了時に録音中だった分は取り消す


def test_mic_failure_reports_error():
    errors = []
    c, rec, eng, fb, _ = make(fail=True, on_error=errors.append)
    c.on_press()
    assert wait_for(lambda: errors)
    assert eng.calls == ["begin", ("end", True)]
    assert fb.sounds == ["error"]
    assert c.state == "idle"
    c.stop()


def test_watchdog_releases_stuck_hotkey():
    released = []
    c, rec, eng, fb, _ = make(key_is_down=lambda vk: False, force_release=lambda: released.append(1))
    c.on_press()
    assert wait_for(lambda: released, timeout=2.0)
    c.stop()


def test_watchdog_quiet_while_keys_down():
    released = []
    c, rec, eng, fb, _ = make(key_is_down=lambda vk: vk in (0xA2, 0x5B), force_release=lambda: released.append(1))
    c.on_press()
    time.sleep(0.8)
    assert released == []
    c.stop()


def test_no_mask_for_hotkey_without_win_or_alt():
    c, rec, eng, fb, masks = make(combo="f13")
    c.on_press()
    assert wait_for(lambda: rec.calls == ["start"])
    assert masks == []
    c.stop()


def test_mask_is_sent_before_microphone_opens():
    order = []
    cfg = config_from_dict({"logging": {"dir": ""}})

    class Rec(FakeRecorder):
        def start(self):
            order.append("mic")
            raise RuntimeError("no mic")

    c = RecordingController(cfg, FakeEngine(), Rec(), FakeFeedback(), HotkeySpec.parse("ctrl+win"),
                            tap_mask=lambda: order.append("mask"))
    c.start()
    c.on_press()
    assert wait_for(lambda: order == ["mask", "mic"])
    c.stop()


def test_quit_while_recording_discards():
    c, rec, eng, fb, _ = make()
    c.on_press()
    assert wait_for(lambda: rec.calls == ["start"])
    c.stop()
    assert eng.calls == ["begin", ("end", True)]


def test_session_callbacks():
    events = []
    cfg = config_from_dict({"logging": {"dir": ""}, "audio": {"tail_ms": 50}, "hotkey": {"min_hold_ms": 100}})
    c = RecordingController(cfg, FakeEngine(), FakeRecorder(), FakeFeedback(), HotkeySpec.parse("ctrl+win"),
                            on_session_start=lambda s: events.append(("start", s)),
                            on_session_stop=lambda s: events.append(("stop", s)),
                            on_session_cancelled=lambda s: events.append(("cancelled", s)))
    c.start()
    c.on_press()
    time.sleep(0.15)
    c.on_release()
    assert wait_for(lambda: c.state == "idle")
    assert events == [("start", 1), ("stop", 1)]
    c.on_press()
    assert wait_for(lambda: len(events) == 3)
    c.cancel_by_user(999)  # 別のセッションの取り消しでは、今の録音は止めない
    time.sleep(0.1)
    assert c.state == "recording"
    c.cancel_by_user(1)
    assert wait_for(lambda: events[-1] == ("cancelled", 1))
    assert c.state == "idle"
    c.stop()
