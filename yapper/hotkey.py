"""プッシュトゥトーク用ホットキー。

- HotkeySpec:     "ctrl+win" のような文字列を仮想キーコード (VK) の組に変換
- HotkeyTracker:  キーの押下/解放イベントから「押されている/離された」を判定する
                  純粋な状態機械（OS 非依存なのでテスト可能）
- WindowsKeyboardHook: pynput の低レベルキーボードフック (WH_KEYBOARD_LL) で
                  ユーザーのキー操作だけを HotkeyTracker に渡す。
                  自分で送出したキー（貼り付けの Ctrl+V 等。dwExtraInfo の目印付き）は無視する。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, Iterable, Optional, Set, Tuple

log = logging.getLogger(__name__)

# --- 仮想キーコード ------------------------------------------------------------
VK_SHIFT, VK_CONTROL, VK_MENU = 0x10, 0x11, 0x12
VK_LSHIFT, VK_RSHIFT = 0xA0, 0xA1
VK_LCONTROL, VK_RCONTROL = 0xA2, 0xA3
VK_LMENU, VK_RMENU = 0xA4, 0xA5
VK_LWIN, VK_RWIN = 0x5B, 0x5C
VK_ESCAPE = 0x1B

MODIFIER_VKS: FrozenSet[int] = frozenset(
    {VK_SHIFT, VK_CONTROL, VK_MENU, VK_LSHIFT, VK_RSHIFT, VK_LCONTROL, VK_RCONTROL, VK_LMENU, VK_RMENU, VK_LWIN, VK_RWIN}
)
WIN_VKS: FrozenSet[int] = frozenset({VK_LWIN, VK_RWIN})
ALT_VKS: FrozenSet[int] = frozenset({VK_MENU, VK_LMENU, VK_RMENU})

_NAMED: Dict[str, Tuple[int, ...]] = {
    "ctrl": (VK_LCONTROL, VK_RCONTROL, VK_CONTROL),
    "control": (VK_LCONTROL, VK_RCONTROL, VK_CONTROL),
    "left_ctrl": (VK_LCONTROL,),
    "right_ctrl": (VK_RCONTROL,),
    "shift": (VK_LSHIFT, VK_RSHIFT, VK_SHIFT),
    "left_shift": (VK_LSHIFT,),
    "right_shift": (VK_RSHIFT,),
    "alt": (VK_LMENU, VK_RMENU, VK_MENU),
    "left_alt": (VK_LMENU,),
    "right_alt": (VK_RMENU,),
    "win": (VK_LWIN, VK_RWIN),
    "windows": (VK_LWIN, VK_RWIN),
    "left_win": (VK_LWIN,),
    "right_win": (VK_RWIN,),
    "space": (0x20,),
    "enter": (0x0D,),
    "tab": (0x09,),
    "esc": (0x1B,),
    "escape": (0x1B,),
    "backspace": (0x08,),
    "insert": (0x2D,),
    "delete": (0x2E,),
    "home": (0x24,),
    "end": (0x23,),
    "page_up": (0x21,),
    "page_down": (0x22,),
    "up": (0x26,),
    "down": (0x28,),
    "left": (0x25,),
    "right": (0x27,),
    "caps_lock": (0x14,),
    "scroll_lock": (0x91,),
    "pause": (0x13,),
    "print_screen": (0x2C,),
    "apps": (0x5D,),
    "menu": (0x5D,),
    # 日本語キーボード
    "muhenkan": (0x1D,),
    "henkan": (0x1C,),
    "kana": (0x15,),
}
for _i in range(1, 25):
    _NAMED[f"f{_i}"] = (0x6F + _i,)  # F1=0x70 ... F24=0x87
_ALIASES = {"cmd": "win", "super": "win", "meta": "win", "option": "alt", "return": "enter", "lwin": "left_win",
            "rwin": "right_win", "lctrl": "left_ctrl", "rctrl": "right_ctrl", "ralt": "right_alt", "lalt": "left_alt",
            "lshift": "left_shift", "rshift": "right_shift", "ctrl_l": "left_ctrl", "ctrl_r": "right_ctrl",
            "alt_l": "left_alt", "alt_r": "right_alt", "alt_gr": "right_alt", "shift_l": "left_shift",
            "shift_r": "right_shift", "pgup": "page_up", "pgdn": "page_down", "ins": "insert", "del": "delete"}


class HotkeyParseError(ValueError):
    pass


def parse_key_token(token: str) -> Tuple[int, ...]:
    t = token.strip().lower().replace(" ", "_").replace("-", "_")
    t = _ALIASES.get(t, t)
    if t in _NAMED:
        return _NAMED[t]
    if len(t) == 1 and ("a" <= t <= "z" or "0" <= t <= "9"):
        return (ord(t.upper()),)
    if t.startswith("vk:"):
        try:
            vk = int(t[3:], 0)
        except ValueError:
            raise HotkeyParseError(f"仮想キーコードの書式が不正です: {token!r}") from None
        if not 0 < vk < 0xFF:
            raise HotkeyParseError(f"仮想キーコードの範囲外です: {token!r}")
        return (vk,)
    raise HotkeyParseError(f"未知のキー名です: {token!r}")


@dataclass(frozen=True)
class HotkeySpec:
    text: str
    groups: Tuple[FrozenSet[int], ...]  # 各要素は「どれか 1 つが押されていればよい」VK の集合

    @classmethod
    def parse(cls, text: str) -> "HotkeySpec":
        tokens = [t for t in text.split("+") if t.strip()]
        if not tokens:
            raise HotkeyParseError("ホットキーが空です")
        groups = []
        for tok in tokens:
            g = frozenset(parse_key_token(tok))
            if g not in groups:
                groups.append(g)
        return cls(text=text, groups=tuple(groups))

    @property
    def all_vks(self) -> FrozenSet[int]:
        out: Set[int] = set()
        for g in self.groups:
            out |= g
        return frozenset(out)

    @property
    def non_modifier_vks(self) -> FrozenSet[int]:
        return frozenset(vk for vk in self.all_vks if vk not in MODIFIER_VKS)

    @property
    def uses_win_or_alt(self) -> bool:
        return bool(self.all_vks & (WIN_VKS | ALT_VKS))

    def satisfied_by(self, pressed: Iterable[int]) -> bool:
        pressed = set(pressed)
        return all(g & pressed for g in self.groups)


class HotkeyTracker:
    """物理キーのイベント列から、ホットキーの「押した/離した/取り消し」を判定する。

    コールバックはキーボードフックのスレッドから呼ばれる。重い処理はせず、
    別スレッドへの受け渡しだけにすること（フックが遅いと Windows に外される）。
    """

    def __init__(
        self,
        spec: HotkeySpec,
        on_press: Callable[[], None],
        on_release: Callable[[], None],
        on_cancel: Callable[[], None],
        cancel_window_s: float = 0.3,
        suppress_non_modifiers: bool = True,
        os_key_is_down: Optional[Callable[[int], bool]] = None,
    ):
        self.spec = spec
        # OS が把握している現在のキー状態（Windows では GetAsyncKeyState）。
        # ロック画面や UAC の画面でキーを離すとフックに解放が届かないため、
        # 録音を始める前に「押されているはず」のキーを OS の状態と突き合わせる。
        self.os_key_is_down = os_key_is_down
        self.on_press = on_press
        self.on_release = on_release
        self.on_cancel = on_cancel
        self.cancel_window_s = cancel_window_s
        self.suppress_non_modifiers = suppress_non_modifiers
        self._lock = threading.Lock()
        self.pressed: Set[int] = set()
        self.active = False
        self._blocked = False  # 取り消し後、ホットキーのキーが全部離されるまで無視
        self._activated_at = 0.0
        self._suppressed_down: Set[int] = set()

    def is_down(self, vk: int) -> bool:
        return vk in self.pressed

    @property
    def os_state_unreliable_vks(self) -> FrozenSet[int]:
        """フックで握りつぶすキーは OS のキー状態に反映されないので、OS には問い合わせない。"""
        return self.spec.non_modifier_vks if self.suppress_non_modifiers else frozenset()

    def _prune_stale(self, current_vk: int) -> None:
        """解放を取りこぼして押されたままになっているキーを、OS の状態を見て取り除く。"""
        if self.os_key_is_down is None:
            return
        skip = self.os_state_unreliable_vks
        for vk in list(self.pressed & self.spec.all_vks):
            # 今まさに処理中のキーは、フックの中ではまだ OS の状態に反映されていない
            if vk == current_vk or vk in skip:
                continue
            try:
                if not self.os_key_is_down(vk):
                    self.pressed.discard(vk)
            except Exception:  # noqa: BLE001
                return

    def handle(self, vk: int, down: bool, t: Optional[float] = None) -> bool:
        """1 つのキーイベントを処理する。戻り値 True ならそのイベントを握りつぶす。"""
        if t is None:
            t = time.monotonic()
        callbacks = []
        suppress = False
        with self._lock:
            if down:
                repeat = vk in self.pressed
                self.pressed.add(vk)
                if self.active and not repeat and vk not in self.spec.all_vks:
                    # 録音中に別のキー: 押し始め直後なら Windows のショートカット操作と見なして取り消す
                    if self.cancel_window_s > 0 and t - self._activated_at <= self.cancel_window_s:
                        self.active = False
                        self._blocked = True
                        callbacks.append(self.on_cancel)
            else:
                self.pressed.discard(vk)

            if down and not self.active and vk in self.spec.all_vks:
                self._prune_stale(vk)
            now_ok = self.spec.satisfied_by(self.pressed)
            if self._blocked and not (self.pressed & self.spec.all_vks):
                self._blocked = False
            if not self.active and now_ok and not self._blocked and down:
                self.active = True
                self._activated_at = t
                callbacks.append(self.on_press)
            elif self.active and not now_ok:
                self.active = False
                callbacks.append(self.on_release)

            # 修飾キー以外のホットキー（例: space, f13）は他のアプリに渡さない
            if self.suppress_non_modifiers and vk in self.spec.non_modifier_vks:
                if down and self.active:
                    self._suppressed_down.add(vk)
                    suppress = True
                elif down and vk in self._suppressed_down:
                    suppress = True  # キーリピート
                elif not down and vk in self._suppressed_down:
                    self._suppressed_down.discard(vk)
                    suppress = True
        for cb in callbacks:
            cb()
        return suppress

    def force_release(self) -> None:
        """押されたままと誤認した場合の救済（ウォッチドッグから呼ぶ）。"""
        callbacks = []
        with self._lock:
            self.pressed -= self.spec.all_vks
            if self.active:
                self.active = False
                callbacks.append(self.on_release)
        for cb in callbacks:
            cb()


# ----------------------------------------------------------------------------
# Windows: 低レベルキーボードフック
# ----------------------------------------------------------------------------
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
LLKHF_LOWER_IL_INJECTED = 0x02
LLKHF_INJECTED = 0x10
# yapper が SendInput で送るイベントに付ける目印（KEYBDINPUT.dwExtraInfo）
YAPPER_EXTRA_INFO = 0x59415050  # "YAPP"


class WindowsKeyboardHook:
    """pynput の Listener を「イベントフィルタ」として使い、ユーザーのキー操作だけを tracker に渡す。"""

    def __init__(self, tracker: HotkeyTracker, intercept: Optional[Callable[[int, bool], bool]] = None):
        self.tracker = tracker
        # tracker より先にキーを見る関数（ポップアップ表示中の Esc 用）。True を返したキーは
        # 握りつぶして他のアプリにも tracker にも渡さない。フックのスレッドで呼ばれるので軽くすること。
        self.intercept = intercept
        self._listener = None
        self.last_event_at = 0.0

    def _filter(self, msg, data) -> bool:
        # ここで例外を出すと pynput のリスナーが止まるので、必ず握りつぶす
        try:
            if (data.dwExtraInfo or 0) == YAPPER_EXTRA_INFO:
                return False  # 自分で送ったキー（貼り付け・マスクキー）は無視（OS には素通し）
            # PowerToys や AutoHotkey のキー割り当て（例: CapsLock→Ctrl）は「送出された」キーとして
            # 届くが、ユーザーの操作なので物理キーと同じに扱う。
            if msg in (WM_KEYDOWN, WM_SYSKEYDOWN):
                down = True
            elif msg in (WM_KEYUP, WM_SYSKEYUP):
                down = False
            else:
                return False
            self.last_event_at = time.monotonic()
            vk = int(data.vkCode)
            if self.intercept is not None and self.intercept(vk, down):
                suppress = True
            else:
                suppress = self.tracker.handle(vk, down)
        except Exception:  # noqa: BLE001
            log.exception("キーボードフックでエラー")
            return False
        if suppress and self._listener is not None:
            self._listener.suppress_event()  # 例外を投げてイベントを握りつぶす（pynput の仕様）
        return False  # pynput 側のコールバックは使わない

    def start(self) -> None:
        from pynput import keyboard

        self._listener = keyboard.Listener(win32_event_filter=self._filter)
        self._listener.daemon = True
        self._listener.start()
        self._listener.wait()
        log.info("ホットキー「%s」を監視しています", self.tracker.spec.text)

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None
