"""SendInput によるキー送出。

貼り付けの Ctrl+V は、録音中（ユーザーが Ctrl+Win を押したまま）にも送る必要がある。
そのまま送ると Win+Ctrl+V（Windows 11 では音声出力の設定が開く）になってしまうため、
1 回の SendInput 呼び出しの中で次の順にキーを送る（途中に物理キーが割り込まない）:

  1. マスクキー (未割り当ての VK 0xE8) … Win/Alt を離してもスタートメニューや
     メニューバーが開かないようにする（AutoHotkey の MenuMaskKey と同じ手法）
  2. 押されている修飾キーをいったん離す
  3. Ctrl+V（設定で変更可）
  4. 物理的にまだ押されている修飾キーを押し直す（OS 上のキー状態を実際と一致させる）
  5. もう一度マスクキー（後で物理的に Win を離したときにスタートメニューが開かないように）
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

from ..hotkey import (
    ALT_VKS,
    VK_LCONTROL,
    VK_LMENU,
    VK_LSHIFT,
    VK_LWIN,
    VK_RCONTROL,
    VK_RMENU,
    VK_RSHIFT,
    VK_RWIN,
    WIN_VKS,
    parse_key_token,
)

log = logging.getLogger(__name__)

INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
MAPVK_VK_TO_VSC = 0

MASK_VK = 0xE8  # 未割り当ての仮想キー
YAPPER_EXTRA_INFO = 0x59415050  # "YAPP": 自分が送ったイベントの目印

# 拡張キー（KEYEVENTF_EXTENDEDKEY が必要なもの）
EXTENDED_VKS = frozenset(
    {VK_RCONTROL, VK_RMENU, VK_LWIN, VK_RWIN, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
     0x2C, 0x2D, 0x2E, 0x5D, 0x6F, 0x90}
)

# 押されたままだと Ctrl+V を邪魔する修飾キー（左右別のコード）
MODIFIERS_TO_RELEASE: Tuple[int, ...] = (VK_LCONTROL, VK_RCONTROL, VK_LSHIFT, VK_RSHIFT, VK_LMENU, VK_RMENU, VK_LWIN, VK_RWIN)

# Windows の型を固定幅で定義する（wintypes.LONG/DWORD は Linux では 8 バイトになり、
# 構造体のサイズをテストで確かめられないため）。ULONG_PTR はポインタ幅。
_LONG = ctypes.c_int32
_DWORD = ctypes.c_uint32
_WORD = ctypes.c_uint16
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", _LONG), ("dy", _LONG), ("mouseData", _DWORD), ("dwFlags", _DWORD),
                ("time", _DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", _WORD), ("wScan", _WORD), ("dwFlags", _DWORD), ("time", _DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", _DWORD), ("wParamL", _WORD), ("wParamH", _WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", _DWORD), ("u", _INPUTUNION)]


KeyEvent = Tuple[int, bool]  # (vk, is_up)


def parse_shortcut(text: str) -> List[int]:
    """"ctrl+v" → [VK_LCONTROL, 'V']。各トークンの代表（先頭）の VK を使う。"""
    vks = []
    for tok in text.split("+"):
        if tok.strip():
            vks.append(parse_key_token(tok)[0])
    if not vks:
        raise ValueError("貼り付けキーが空です")
    return vks


def build_paste_events(
    paste_vks: Sequence[int], release: Sequence[int], restore: Sequence[int]
) -> List[KeyEvent]:
    """貼り付けのために送るキーイベント列を作る（純粋関数・テスト対象）。"""
    events: List[KeyEvent] = []
    if release:
        if any(vk in WIN_VKS or vk in ALT_VKS for vk in release):
            events += [(MASK_VK, False), (MASK_VK, True)]
        events += [(vk, True) for vk in release]
    events += [(vk, False) for vk in paste_vks]
    events += [(vk, True) for vk in reversed(paste_vks)]
    if restore:
        events += [(vk, False) for vk in restore]
        if any(vk in WIN_VKS or vk in ALT_VKS for vk in restore):
            events += [(MASK_VK, False), (MASK_VK, True)]
    return events


class KeySender:
    def __init__(self):
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = (wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
        self._user32.SendInput.restype = wt.UINT
        self._user32.MapVirtualKeyW.argtypes = (wt.UINT, wt.UINT)
        self._user32.MapVirtualKeyW.restype = wt.UINT
        self._user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
        self._user32.GetAsyncKeyState.restype = wt.SHORT

    # --- 状態 ----------------------------------------------------------
    def is_down(self, vk: int) -> bool:
        return bool(self._user32.GetAsyncKeyState(vk) & 0x8000)

    def held_modifiers(self) -> List[int]:
        return [vk for vk in MODIFIERS_TO_RELEASE if self.is_down(vk)]

    # --- 送出 ----------------------------------------------------------
    def _make_input(self, vk: int, up: bool) -> INPUT:
        flags = KEYEVENTF_KEYUP if up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        scan = self._user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC) & 0xFF
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=YAPPER_EXTRA_INFO)
        return inp

    def send(self, events: Iterable[KeyEvent]) -> bool:
        events = list(events)
        if not events:
            return True
        arr = (INPUT * len(events))(*[self._make_input(vk, up) for vk, up in events])
        n = self._user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
        if n != len(events):
            err = ctypes.get_last_error()
            log.warning("SendInput が %d/%d 件しか送れませんでした (error=%d)。管理者権限のウィンドウには入力できません。",
                        n, len(events), err)
            return False
        return True

    def tap_mask(self) -> None:
        self.send([(MASK_VK, False), (MASK_VK, True)])

    def paste(
        self,
        paste_vks: Sequence[int],
        release_held: bool = True,
        physically_down: Optional[Callable[[int], bool]] = None,
    ) -> List[int]:
        """貼り付けキーを送る。押し直した修飾キーのリストを返す。"""
        release = self.held_modifiers() if release_held else []
        if physically_down is not None:
            restore = [vk for vk in release if physically_down(vk)]
        else:
            restore = list(release)
        self.send(build_paste_events(paste_vks, release, restore))
        return restore

    def release_if_not_held(self, vks: Sequence[int], physically_down: Callable[[int], bool]) -> None:
        """押し直した直後に物理キーが離されていた場合の後始末（押しっぱなし防止）。"""
        stuck = [vk for vk in vks if not physically_down(vk) and self.is_down(vk)]
        if stuck:
            log.debug("押し直した修飾キーが既に離されていたので解放します: %s", [hex(v) for v in stuck])
            events = [(vk, True) for vk in stuck]
            if any(vk in WIN_VKS or vk in ALT_VKS for vk in stuck):
                events = [(MASK_VK, False), (MASK_VK, True)] + events
            self.send(events)
