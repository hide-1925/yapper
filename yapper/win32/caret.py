"""入力中の文字カーソル（キャレット）の画面上の位置を調べる（Win32 / ctypes）。

1. GetGUIThreadInfo: Win32 の標準的な入力欄（メモ帳など）はシステムのキャレットを使うので、
   前面ウィンドウのスレッドから位置が取れる。
2. MSAA の OBJID_CARET: システムのキャレットを使わないアプリ（Chrome / Edge、Office など）も
   アクセシビリティ経由で位置を公開していることが多い。
3. どちらも取れなければ None（呼び出し側でマウス位置に出す）。

対象アプリが応答しないと 2 で待たされるので、別スレッドで実行して時間切れにする。
座標は物理ピクセル（プロセスを Per-Monitor DPI 対応にしている前提）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import threading
from typing import Optional

from ..popup import Rect

log = logging.getLogger(__name__)

OBJID_CARET = 0xFFFFFFF8  # (LONG)-8
COINIT_MULTITHREADED = 0x0
VT_I4 = 3
CHILDID_SELF = 0


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hwndActive", wt.HWND), ("hwndFocus", wt.HWND),
                ("hwndCapture", wt.HWND), ("hwndMenuOwner", wt.HWND), ("hwndMoveSize", wt.HWND),
                ("hwndCaret", wt.HWND), ("rcCaret", wt.RECT)]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]


# IID_IAccessible {618736E0-3C3D-11CF-810C-00AA00389B71}
IID_IAccessible = GUID(0x618736E0, 0x3C3D, 0x11CF, (ctypes.c_ubyte * 8)(0x81, 0x0C, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71))


class _VARIANT_U(ctypes.Union):
    _fields_ = [("lVal", ctypes.c_long), ("llVal", ctypes.c_longlong), ("rec", ctypes.c_void_p * 2)]


class VARIANT(ctypes.Structure):
    _fields_ = [("vt", wt.WORD), ("r1", wt.WORD), ("r2", wt.WORD), ("r3", wt.WORD), ("u", _VARIANT_U)]


_IACC_RELEASE = 2
_IACC_ACCLOCATION = 22  # IUnknown(3) + IDispatch(4) + get_accParent … accSelect(15) の次


def _user32():
    u = ctypes.WinDLL("user32", use_last_error=True)
    u.GetForegroundWindow.argtypes = ()
    u.GetForegroundWindow.restype = wt.HWND
    u.GetWindowThreadProcessId.argtypes = (wt.HWND, ctypes.POINTER(wt.DWORD))
    u.GetWindowThreadProcessId.restype = wt.DWORD
    u.GetGUIThreadInfo.argtypes = (wt.DWORD, ctypes.POINTER(GUITHREADINFO))
    u.GetGUIThreadInfo.restype = wt.BOOL
    u.ClientToScreen.argtypes = (wt.HWND, ctypes.POINTER(wt.POINT))
    u.ClientToScreen.restype = wt.BOOL
    u.GetClientRect.argtypes = (wt.HWND, ctypes.POINTER(wt.RECT))
    u.GetClientRect.restype = wt.BOOL
    return u


def _client_to_physical(u, hwnd, x: int, y: int) -> wt.POINT:
    """キャレットのクライアント座標を、物理ピクセルの画面座標にする。

    DPI 非対応のアプリが返す座標は論理座標なので、そのアプリの DPI 文脈で画面座標にしてから
    物理座標に変換する（LogicalToPhysicalPointForPerMonitorDPI）。
    """
    pt = wt.POINT(x, y)
    try:
        u.GetWindowDpiAwarenessContext.argtypes = (wt.HWND,)
        u.GetWindowDpiAwarenessContext.restype = ctypes.c_void_p
        u.SetThreadDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        u.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        u.LogicalToPhysicalPointForPerMonitorDPI.argtypes = (wt.HWND, ctypes.POINTER(wt.POINT))
        u.LogicalToPhysicalPointForPerMonitorDPI.restype = wt.BOOL
        ctx = u.GetWindowDpiAwarenessContext(hwnd)
        old = u.SetThreadDpiAwarenessContext(ctx) if ctx else None
        try:
            u.ClientToScreen(hwnd, ctypes.byref(pt))
        finally:
            if old:
                u.SetThreadDpiAwarenessContext(old)
        u.LogicalToPhysicalPointForPerMonitorDPI(hwnd, ctypes.byref(pt))
    except AttributeError:  # 古い Windows
        pt = wt.POINT(x, y)
        u.ClientToScreen(hwnd, ctypes.byref(pt))
    return pt


def _system_caret(u) -> Optional[Rect]:
    fg = u.GetForegroundWindow()
    if not fg:
        return None
    tid = u.GetWindowThreadProcessId(fg, None)
    gti = GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(GUITHREADINFO)
    if not u.GetGUIThreadInfo(tid, ctypes.byref(gti)):
        return None
    rc = gti.rcCaret
    if gti.hwndCaret and rc.bottom > rc.top:
        # 実際の位置と関係ない固定位置を返すアプリがあるので、ウィンドウ内に収まっているかだけ確かめる
        client = wt.RECT()
        if u.GetClientRect(gti.hwndCaret, ctypes.byref(client)):
            inside = (client.left <= rc.left <= client.right + 2) and (client.top <= rc.top <= client.bottom + 2)
            if not inside:
                return None
        p1 = _client_to_physical(u, gti.hwndCaret, rc.left, rc.top)
        p2 = _client_to_physical(u, gti.hwndCaret, rc.right, rc.bottom)
        return Rect(p1.x, p1.y, max(p1.x, p2.x), max(p1.y + 1, p2.y))
    return None


def _msaa_caret(u) -> Optional[Rect]:
    fg = u.GetForegroundWindow()
    if not fg:
        return None
    tid = u.GetWindowThreadProcessId(fg, None)
    gti = GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(GUITHREADINFO)
    hwnd = gti.hwndFocus if u.GetGUIThreadInfo(tid, ctypes.byref(gti)) and gti.hwndFocus else fg

    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = (ctypes.c_void_p, wt.DWORD)
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = ()
    ole32.CoUninitialize.restype = None
    oleacc = ctypes.WinDLL("oleacc")
    oleacc.AccessibleObjectFromWindow.argtypes = (wt.HWND, wt.DWORD, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
    oleacc.AccessibleObjectFromWindow.restype = ctypes.c_long

    hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    try:
        pacc = ctypes.c_void_p()
        hr = oleacc.AccessibleObjectFromWindow(hwnd, OBJID_CARET, ctypes.byref(IID_IAccessible), ctypes.byref(pacc))
        if hr != 0 or not pacc.value:
            return None
        vtbl = ctypes.cast(pacc, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        release = ctypes.WINFUNCTYPE(wt.ULONG, ctypes.c_void_p)(vtbl[_IACC_RELEASE])
        acc_location = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_long),
            ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_long), VARIANT,
        )(vtbl[_IACC_ACCLOCATION])
        try:
            x, y, w, h = ctypes.c_long(), ctypes.c_long(), ctypes.c_long(), ctypes.c_long()
            child = VARIANT()
            child.vt = VT_I4
            child.u.lVal = CHILDID_SELF
            hr = acc_location(pacc, ctypes.byref(x), ctypes.byref(y), ctypes.byref(w), ctypes.byref(h), child)
        finally:
            release(pacc)
        if hr != 0 or h.value <= 0:
            return None
        if x.value == 0 and y.value == 0:
            return None  # キャレットが無いとき (0,0) を返すアプリがある
        return Rect(x.value, y.value, x.value + max(1, w.value), y.value + h.value)
    finally:
        if hr_init >= 0:
            ole32.CoUninitialize()


def find_caret(timeout: float = 0.2) -> Optional[Rect]:
    """前面アプリの文字カーソル位置。分からなければ None。timeout 秒以上は待たない。"""
    result = {}

    def work():
        try:
            from .popup_window import set_thread_dpi_aware

            set_thread_dpi_aware()
            u = _user32()
            r = _system_caret(u)
            if r is None:
                r = _msaa_caret(u)
            result["rect"] = r
        except Exception:  # noqa: BLE001
            log.debug("文字カーソル位置の取得に失敗", exc_info=True)

    t = threading.Thread(target=work, name="yapper-caret", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        log.debug("文字カーソル位置の取得が時間切れ（%.0fms）", timeout * 1000)
        return None
    return result.get("rect")
