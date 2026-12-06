"""入力欄のそばに出すポップアップウィンドウ（Win32 / ctypes）。

- フォーカスを奪わない（WS_EX_NOACTIVATE、表示も SWP_NOACTIVATE）。入力先アプリの
  文字カーソルはそのまま残るので、確定後の貼り付けは元の入力欄に入る。
- マウス操作は下のウィンドウに素通し（WS_EX_LAYERED | WS_EX_TRANSPARENT）。
- 常に最前面、タスクバーに出ない（WS_EX_TOPMOST | WS_EX_TOOLWINDOW）。
- ウィンドウは専用スレッドで作り、そのスレッドでメッセージループを回す。
  他のスレッドからは状態を書き換えて PostMessage で知らせるだけ（スレッドセーフ）。
- 座標は物理ピクセル（プロセスを Per-Monitor DPI 対応にしておくこと: set_process_dpi_aware）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import threading
from typing import Optional

from ..config import PopupConfig
from ..popup import STATUS_EMPTY, STATUS_LISTENING, STATUS_TRANSCRIBING, Rect, place_popup

log = logging.getLogger(__name__)

LRESULT = ctypes.c_ssize_t
# WINFUNCTYPE は Windows にしか無い（他の OS でも import だけは通るようにする）
_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
WNDPROC = _WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_MOUSEACTIVATE = 0x0021
WM_APP_REFRESH = 0x8001
MA_NOACTIVATE = 3

SW_HIDE = 0
HWND_TOPMOST = wt.HWND(-1)
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
LWA_ALPHA = 0x2

DT_LEFT = 0x0
DT_WORDBREAK = 0x10
DT_SINGLELINE = 0x20
DT_CALCRECT = 0x400
DT_NOPREFIX = 0x800
DT_EDITCONTROL = 0x2000

FW_NORMAL, FW_BOLD = 400, 700
DEFAULT_CHARSET = 1
CLEARTYPE_QUALITY = 5
TRANSPARENT_BK = 1
MONITOR_DEFAULTTONEAREST = 2
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2


def _rgb(r: int, g: int, b: int) -> int:
    return r | (g << 8) | (b << 16)


BG = _rgb(32, 33, 36)
BORDER = _rgb(95, 99, 104)
FG = _rgb(241, 243, 244)
HINT = _rgb(154, 160, 166)
STATUS_STYLE = {
    STATUS_LISTENING: ("● 聞き取り中", _rgb(255, 95, 86)),
    STATUS_TRANSCRIBING: ("● 認識中…", _rgb(255, 189, 46)),
    STATUS_EMPTY: ("聞き取れませんでした", HINT),
}
HINT_TEXT = "話してください（Esc で取り消し）"
FONT_FACES = ("Yu Gothic UI", "Meiryo UI", "Segoe UI")


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [("hdc", wt.HDC), ("fErase", wt.BOOL), ("rcPaint", wt.RECT), ("fRestore", wt.BOOL),
                ("fIncUpdate", wt.BOOL), ("rgbReserved", wt.BYTE * 32)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


def _bind():
    u = ctypes.WinDLL("user32", use_last_error=True)
    g = ctypes.WinDLL("gdi32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    sig = [
        (u.RegisterClassExW, (ctypes.POINTER(WNDCLASSEXW),), wt.ATOM),
        (u.CreateWindowExW, (wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID), wt.HWND),
        (u.DefWindowProcW, (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM), LRESULT),
        (u.GetMessageW, (ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT), ctypes.c_int),
        (u.TranslateMessage, (ctypes.POINTER(wt.MSG),), wt.BOOL),
        (u.DispatchMessageW, (ctypes.POINTER(wt.MSG),), LRESULT),
        (u.PostMessageW, (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM), wt.BOOL),
        (u.PostQuitMessage, (ctypes.c_int,), None),
        (u.DestroyWindow, (wt.HWND,), wt.BOOL),
        (u.ShowWindow, (wt.HWND, ctypes.c_int), wt.BOOL),
        (u.SetWindowPos, (wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT), wt.BOOL),
        (u.InvalidateRect, (wt.HWND, ctypes.c_void_p, wt.BOOL), wt.BOOL),
        (u.UpdateWindow, (wt.HWND,), wt.BOOL),
        (u.BeginPaint, (wt.HWND, ctypes.POINTER(PAINTSTRUCT)), wt.HDC),
        (u.EndPaint, (wt.HWND, ctypes.POINTER(PAINTSTRUCT)), wt.BOOL),
        (u.GetClientRect, (wt.HWND, ctypes.POINTER(wt.RECT)), wt.BOOL),
        (u.GetDC, (wt.HWND,), wt.HDC),
        (u.ReleaseDC, (wt.HWND, wt.HDC), ctypes.c_int),
        (u.FillRect, (wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH), ctypes.c_int),
        (u.FrameRect, (wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH), ctypes.c_int),
        (u.DrawTextW, (wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT), ctypes.c_int),
        (u.SetLayeredWindowAttributes, (wt.HWND, wt.COLORREF, wt.BYTE, wt.DWORD), wt.BOOL),
        (u.MonitorFromPoint, (wt.POINT, wt.DWORD), wt.HMONITOR),
        (u.GetMonitorInfoW, (wt.HMONITOR, ctypes.POINTER(MONITORINFO)), wt.BOOL),
        (u.GetCursorPos, (ctypes.POINTER(wt.POINT),), wt.BOOL),
        (g.CreateFontW, (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.DWORD, wt.DWORD,
                         wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPCWSTR), wt.HFONT),
        (g.SelectObject, (wt.HDC, wt.HGDIOBJ), wt.HGDIOBJ),
        (g.DeleteObject, (wt.HGDIOBJ,), wt.BOOL),
        (g.CreateSolidBrush, (wt.COLORREF,), wt.HBRUSH),
        (g.SetTextColor, (wt.HDC, wt.COLORREF), wt.COLORREF),
        (g.SetBkMode, (wt.HDC, ctypes.c_int), ctypes.c_int),
        (k.GetModuleHandleW, (wt.LPCWSTR,), wt.HMODULE),
    ]
    for fn, args, res in sig:
        fn.argtypes = args
        fn.restype = res
    return u, g, k


def monitor_dpi(u, pt: wt.POINT) -> int:
    """点がある画面の DPI（取得できなければ 96）。"""
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.GetDpiForMonitor.argtypes = (wt.HMONITOR, ctypes.c_int, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT))
        shcore.GetDpiForMonitor.restype = ctypes.c_long
        hmon = u.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        x, y = wt.UINT(), wt.UINT()
        if shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(x), ctypes.byref(y)) == 0 and x.value:
            return int(x.value)
    except (OSError, AttributeError):
        pass
    return 96


def work_area(u, pt: wt.POINT) -> Rect:
    hmon = u.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if hmon and u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        r = mi.rcWork
        return Rect(r.left, r.top, r.right, r.bottom)
    return Rect(0, 0, 1920, 1080)


class PopupWindow:
    """PopupView の Windows 実装。"""

    def __init__(self, cfg: PopupConfig):
        self.cfg = cfg
        # インスタンスごとに別のクラス名にする（同名だと先に登録した WNDPROC が使われてしまう）
        self.CLASS_NAME = f"YapperDictationPopup_{id(self):x}"
        self._u, self._g, self._k = _bind()
        self._lock = threading.Lock()
        self._visible = False
        self._anchor: Optional[Rect] = None
        self._status = STATUS_LISTENING
        self._text = ""
        self._dpi = 96
        self._fonts = {}
        self._hwnd = None
        self._ready = threading.Event()
        self._wndproc = WNDPROC(self._proc)  # GC されないよう保持
        self._thread = threading.Thread(target=self._run, name="yapper-popup", daemon=True)
        self._thread.start()
        if not self._ready.wait(5.0) or not self._hwnd:
            raise RuntimeError("ポップアップウィンドウを作成できませんでした")

    # --- PopupView（どのスレッドからでも） -------------------------------
    def present(self, anchor: Optional[Rect], status: str, text: str) -> None:
        with self._lock:
            self._anchor = anchor
            self._status, self._text = status, text
            self._visible = True
        self._post()

    def update(self, status: str, text: str) -> None:
        with self._lock:
            self._status, self._text = status, text
        self._post()

    def hide(self) -> None:
        with self._lock:
            self._visible = False
        self._post()

    def close(self) -> None:
        if self._hwnd:
            self._u.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
            self._thread.join(2.0)

    def _post(self) -> None:
        if self._hwnd:
            self._u.PostMessageW(self._hwnd, WM_APP_REFRESH, 0, 0)

    # --- ウィンドウスレッド ----------------------------------------------
    def _run(self) -> None:
        u = self._u
        set_thread_dpi_aware()  # プロセス全体の設定に失敗していても、このスレッドは物理ピクセルで扱う
        try:
            hinst = self._k.GetModuleHandleW(None)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinst
            wc.lpszClassName = self.CLASS_NAME
            if not u.RegisterClassExW(ctypes.byref(wc)):
                err = ctypes.get_last_error()
                if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                    raise OSError(err, "RegisterClassExW")
            ex = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TRANSPARENT
            hwnd = u.CreateWindowExW(ex, self.CLASS_NAME, "yapper", WS_POPUP, 0, 0, 10, 10, None, None, hinst, None)
            if not hwnd:
                raise OSError(ctypes.get_last_error(), "CreateWindowExW")
            alpha = max(80, min(255, int(round(self.cfg.opacity * 255))))
            u.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA)
            try:  # Windows 11 なら角を丸くする（失敗しても無視）
                dwm = ctypes.WinDLL("dwmapi")
                pref = ctypes.c_int(DWMWCP_ROUND)
                dwm.DwmSetWindowAttribute(wt.HWND(hwnd), DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), 4)
            except (OSError, AttributeError):
                pass
            self._hwnd = hwnd
        except Exception:  # noqa: BLE001
            log.exception("ポップアップウィンドウの作成に失敗")
            self._ready.set()
            return
        self._ready.set()
        msg = wt.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
        self._delete_fonts()

    def _proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_APP_REFRESH:
                self._refresh(hwnd)
                return 0
            if msg == WM_PAINT:
                self._paint(hwnd)
                return 0
            if msg == WM_ERASEBKGND:
                return 1  # WM_PAINT で全面を塗る
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_CLOSE:
                self._u.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                self._hwnd = None
                self._u.PostQuitMessage(0)
                return 0
        except Exception:  # noqa: BLE001
            log.exception("ポップアップの描画でエラー")
        return self._u.DefWindowProcW(hwnd, msg, wparam, lparam)

    # --- 描画 ----------------------------------------------------------
    def _font(self, kind: str):
        key = (kind, self._dpi)
        f = self._fonts.get(key)
        if f:
            return f
        pt = self.cfg.font_size if kind == "body" else max(8, self.cfg.font_size - 3)
        height = -int(round(pt * self._dpi / 72))
        weight = FW_BOLD if kind == "status" else FW_NORMAL
        for face in FONT_FACES:
            f = self._g.CreateFontW(height, 0, 0, 0, weight, 0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, face)
            if f:
                break
        self._fonts[key] = f
        return f

    def _delete_fonts(self) -> None:
        for f in self._fonts.values():
            if f:
                self._g.DeleteObject(f)
        self._fonts.clear()

    def _content(self):
        with self._lock:
            status, text = self._status, self._text
        label, color = STATUS_STYLE.get(status, STATUS_STYLE[STATUS_LISTENING])
        if status == STATUS_EMPTY:
            body, body_color = "", HINT
        elif text:
            body, body_color = text, FG
        else:
            body, body_color = (HINT_TEXT if status == STATUS_LISTENING else ""), HINT
        return label, color, body, body_color

    def _metrics(self):
        s = self._dpi / 96.0
        return int(12 * s), int(6 * s), int(self.cfg.max_width * s), int(200 * s)  # pad, gap, max_w, min_w

    def _measure(self, hdc, font, text: str, width: int, single: bool):
        if not text:
            return 0, 0
        old = self._g.SelectObject(hdc, font)
        rc = wt.RECT(0, 0, width, 0)
        flags = DT_CALCRECT | DT_NOPREFIX | (DT_SINGLELINE if single else DT_WORDBREAK | DT_EDITCONTROL)
        self._u.DrawTextW(hdc, text, -1, ctypes.byref(rc), flags)
        self._g.SelectObject(hdc, old)
        return rc.right - rc.left, rc.bottom - rc.top

    def _refresh(self, hwnd) -> None:
        with self._lock:
            visible, anchor = self._visible, self._anchor
        if not visible:
            self._u.ShowWindow(hwnd, SW_HIDE)
            return
        if anchor is None:  # 位置が分からないときはマウスの下
            pt = wt.POINT()
            self._u.GetCursorPos(ctypes.byref(pt))
            anchor = Rect(pt.x, pt.y, pt.x, pt.y + 20)
        apt = wt.POINT(anchor.left, anchor.bottom)
        dpi = monitor_dpi(self._u, apt)
        if dpi != self._dpi:
            self._dpi = dpi
        pad, gap, max_w, min_w = self._metrics()
        label, _c, body, _bc = self._content()
        hdc = self._u.GetDC(hwnd)
        try:
            sw, sh = self._measure(hdc, self._font("status"), label, max_w - 2 * pad, True)
            bw, bh = self._measure(hdc, self._font("body"), body, max_w - 2 * pad, False)
        finally:
            self._u.ReleaseDC(hwnd, hdc)
        w = max(min_w, min(max_w, max(sw, bw) + 2 * pad))
        h = pad + sh + (gap + bh if bh else 0) + pad
        work = work_area(self._u, apt)
        h = min(h, work.height)
        x, y = place_popup(anchor, (w, h), work, gap)
        self._u.InvalidateRect(hwnd, None, True)
        self._u.SetWindowPos(hwnd, HWND_TOPMOST, x, y, w, h, SWP_NOACTIVATE | SWP_SHOWWINDOW)
        self._u.UpdateWindow(hwnd)  # 表示直後に前回の内容が一瞬見えないよう、すぐ描き直す

    def _paint(self, hwnd) -> None:
        ps = PAINTSTRUCT()
        hdc = self._u.BeginPaint(hwnd, ctypes.byref(ps))
        try:
            rc = wt.RECT()
            self._u.GetClientRect(hwnd, ctypes.byref(rc))
            bg = self._g.CreateSolidBrush(BG)
            border = self._g.CreateSolidBrush(BORDER)
            self._u.FillRect(hdc, ctypes.byref(rc), bg)
            self._u.FrameRect(hdc, ctypes.byref(rc), border)
            self._g.DeleteObject(bg)
            self._g.DeleteObject(border)
            pad, gap, _max_w, _min_w = self._metrics()
            label, color, body, body_color = self._content()
            self._g.SetBkMode(hdc, TRANSPARENT_BK)
            old = self._g.SelectObject(hdc, self._font("status"))
            self._g.SetTextColor(hdc, color)
            r = wt.RECT(rc.left + pad, rc.top + pad, rc.right - pad, rc.bottom - pad)
            self._u.DrawTextW(hdc, label, -1, ctypes.byref(r), DT_LEFT | DT_SINGLELINE | DT_NOPREFIX)
            _sw, sh = self._measure(hdc, self._font("status"), label, r.right - r.left, True)
            if body:
                self._g.SelectObject(hdc, self._font("body"))
                self._g.SetTextColor(hdc, body_color)
                rb = wt.RECT(r.left, r.top + sh + gap, r.right, r.bottom)
                self._u.DrawTextW(hdc, body, -1, ctypes.byref(rb), DT_LEFT | DT_WORDBREAK | DT_EDITCONTROL | DT_NOPREFIX)
            self._g.SelectObject(hdc, old)
        finally:
            self._u.EndPaint(hwnd, ctypes.byref(ps))


def set_process_dpi_aware() -> None:
    """座標を物理ピクセルで扱えるよう、プロセスを Per-Monitor DPI 対応にする（ウィンドウ作成前に呼ぶ）。"""
    try:
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        u.SetProcessDpiAwarenessContext.restype = wt.BOOL
        if u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            return
        log.warning("DPI 対応の設定に失敗しました (error=%d)。ポップアップの位置がずれることがあります",
                    ctypes.get_last_error())
    except (OSError, AttributeError):
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except (OSError, AttributeError):
        pass


def set_thread_dpi_aware() -> None:
    """呼び出したスレッドだけを Per-Monitor DPI 対応にする（ウィンドウ・座標を扱うスレッドの先頭で呼ぶ）。"""
    try:
        u = ctypes.WinDLL("user32")
        u.SetThreadDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        u.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        u.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    except (OSError, AttributeError):
        pass
