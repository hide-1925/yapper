import pytest

from yapper.hotkey import (
    VK_LCONTROL,
    VK_LMENU,
    VK_LWIN,
    VK_RCONTROL,
    VK_RWIN,
    HotkeyParseError,
    HotkeySpec,
    HotkeyTracker,
)

VK_SPACE, VK_D, VK_A = 0x20, 0x44, 0x41


def test_parse_ctrl_win():
    spec = HotkeySpec.parse("ctrl+win")
    assert len(spec.groups) == 2
    assert VK_LCONTROL in spec.groups[0] and VK_RCONTROL in spec.groups[0]
    assert spec.groups[1] == frozenset({VK_LWIN, VK_RWIN})
    assert spec.uses_win_or_alt
    assert spec.non_modifier_vks == frozenset()


@pytest.mark.parametrize(
    "text,vk",
    [("f13", 0x7C), ("F1", 0x70), ("space", 0x20), ("right_alt", 0xA5), ("vk:0x87", 0x87), ("a", 0x41),
     ("muhenkan", 0x1D), ("cmd", VK_LWIN)],
)
def test_parse_single(text, vk):
    assert vk in HotkeySpec.parse(text).all_vks


@pytest.mark.parametrize("text", ["", "ctrl+bogus", "vk:zz", "vk:0x1FF"])
def test_parse_errors(text):
    with pytest.raises(HotkeyParseError):
        HotkeySpec.parse(text)


class Rec:
    def __init__(self):
        self.events = []

    def tracker(self, combo="ctrl+win", **kw):
        return HotkeyTracker(
            HotkeySpec.parse(combo),
            on_press=lambda: self.events.append("press"),
            on_release=lambda: self.events.append("release"),
            on_cancel=lambda: self.events.append("cancel"),
            **kw,
        )


def test_press_and_release_any_order():
    r = Rec()
    t = r.tracker()
    t.handle(VK_LCONTROL, True, 0.0)
    assert r.events == []
    t.handle(VK_LWIN, True, 0.1)
    assert r.events == ["press"]
    t.handle(VK_LWIN, True, 0.2)  # キーリピート
    t.handle(VK_LCONTROL, True, 0.2)
    assert r.events == ["press"]
    t.handle(VK_LWIN, False, 1.0)
    assert r.events == ["press", "release"]
    t.handle(VK_LCONTROL, False, 1.1)
    # 逆順でも同じ
    t.handle(VK_RWIN, True, 2.0)
    t.handle(VK_RCONTROL, True, 2.1)
    t.handle(VK_RCONTROL, False, 3.0)
    assert r.events == ["press", "release", "press", "release"]


def test_other_key_soon_after_press_cancels_until_full_release():
    r = Rec()
    t = r.tracker(cancel_window_s=0.3)
    t.handle(VK_LWIN, True, 0.0)
    t.handle(VK_LCONTROL, True, 0.05)
    t.handle(VK_D, True, 0.15)  # Win+Ctrl+D（仮想デスクトップ）
    assert r.events == ["press", "cancel"]
    t.handle(VK_D, False, 0.2)
    t.handle(VK_LCONTROL, False, 0.3)
    t.handle(VK_LCONTROL, True, 0.4)  # Win を押したまま Ctrl を押し直しても再開しない
    assert r.events == ["press", "cancel"]
    t.handle(VK_LCONTROL, False, 0.5)
    t.handle(VK_LWIN, False, 0.6)
    t.handle(VK_LCONTROL, True, 1.0)
    t.handle(VK_LWIN, True, 1.1)
    assert r.events == ["press", "cancel", "press"]


def test_other_key_after_window_keeps_recording():
    r = Rec()
    t = r.tracker(cancel_window_s=0.3)
    t.handle(VK_LCONTROL, True, 0.0)
    t.handle(VK_LWIN, True, 0.0)
    t.handle(VK_A, True, 2.0)
    t.handle(VK_A, False, 2.1)
    assert r.events == ["press"]
    assert t.active


def test_suppress_non_modifier_key():
    r = Rec()
    t = r.tracker("ctrl+space")
    assert t.handle(VK_SPACE, True, 0.0) is False  # Ctrl 無しの Space は素通し
    assert t.handle(VK_SPACE, False, 0.05) is False
    assert t.handle(VK_LCONTROL, True, 0.1) is False  # 修飾キーは素通し
    assert t.handle(VK_SPACE, True, 0.2) is True
    assert t.handle(VK_SPACE, True, 0.25) is True  # リピートも握りつぶす
    assert r.events == ["press"]
    assert t.handle(VK_SPACE, False, 1.0) is True
    assert r.events == ["press", "release"]
    assert t.handle(VK_LCONTROL, False, 1.1) is False


def test_suppression_can_be_disabled():
    r = Rec()
    t = r.tracker("f13", suppress_non_modifiers=False)
    assert t.handle(0x7C, True, 0.0) is False
    assert r.events == ["press"]


def test_force_release():
    r = Rec()
    t = r.tracker("ctrl+alt")
    t.handle(VK_LCONTROL, True, 0.0)
    t.handle(VK_LMENU, True, 0.0)
    t.force_release()
    assert r.events == ["press", "release"]
    assert not t.is_down(VK_LCONTROL)
