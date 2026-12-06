"""Windows クリップボードの退避・書き込み・復元（ctypes）。

pyperclip はテキストしか扱えないため、元の内容が画像やファイル一覧でも
戻せるように Win32 API を直接使う。

- 退避: クリップボードにある全形式のうち、HGLOBAL で表されるもの
  （テキスト、HTML、RTF、DIB 画像、ファイル一覧 CF_HDROP など）のバイト列を
  列挙順のまま保存する。GDI ハンドル系（CF_BITMAP 等）は保存しないが、
  画像は CF_DIB / CF_DIBV5 として保存されるので、Windows が CF_BITMAP を自動合成する。
- 書き込み: CF_UNICODETEXT に加えて、Windows のクリップボード履歴・クラウド同期に
  載せないための形式 (CanIncludeInClipboardHistory / CanUploadToCloudClipboard = 0) を付ける。
- 復元: 書き込み後にクリップボードが他から変更されていない場合（シーケンス番号が同じ）
  だけ元に戻す。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

log = logging.getLogger(__name__)

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

# 保存しない形式（HGLOBAL ではない / 中身に別ハンドルを含む / 所有者描画）
_SKIP_FORMATS = {
    2,     # CF_BITMAP (HBITMAP)
    3,     # CF_METAFILEPICT (中に HMETAFILE を含む)
    9,     # CF_PALETTE
    14,    # CF_ENHMETAFILE
    0x80,  # CF_OWNERDISPLAY
    0x82,  # CF_DSPBITMAP
    0x83,  # CF_DSPMETAFILEPICT
    0x8E,  # CF_DSPENHMETAFILE
}


def _skip_format(fmt: int) -> bool:
    return fmt in _SKIP_FORMATS or 0x0200 <= fmt <= 0x03FF  # CF_PRIVATE*/CF_GDIOBJ*


@dataclass
class ClipboardSnapshot:
    items: List[Tuple[int, bytes]] = field(default_factory=list)  # (format, data) 列挙順
    skipped: List[int] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.items

    @property
    def total_bytes(self) -> int:
        return sum(len(d) for _, d in self.items)


class ClipboardError(RuntimeError):
    pass


class WindowsClipboard:
    def __init__(self, open_retries: int = 50, open_retry_interval: float = 0.01):
        self.open_retries = open_retries
        self.open_retry_interval = open_retry_interval
        u = ctypes.WinDLL("user32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._u, self._k = u, k
        u.OpenClipboard.argtypes = (wt.HWND,)
        u.OpenClipboard.restype = wt.BOOL
        u.CloseClipboard.argtypes = ()
        u.CloseClipboard.restype = wt.BOOL
        u.EmptyClipboard.argtypes = ()
        u.EmptyClipboard.restype = wt.BOOL
        u.EnumClipboardFormats.argtypes = (wt.UINT,)
        u.EnumClipboardFormats.restype = wt.UINT
        u.GetClipboardData.argtypes = (wt.UINT,)
        u.GetClipboardData.restype = wt.HANDLE
        u.SetClipboardData.argtypes = (wt.UINT, wt.HANDLE)
        u.SetClipboardData.restype = wt.HANDLE
        u.GetClipboardSequenceNumber.argtypes = ()
        u.GetClipboardSequenceNumber.restype = wt.DWORD
        u.RegisterClipboardFormatW.argtypes = (wt.LPCWSTR,)
        u.RegisterClipboardFormatW.restype = wt.UINT
        u.CreateWindowExW.argtypes = (wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID)
        u.CreateWindowExW.restype = wt.HWND
        u.DestroyWindow.argtypes = (wt.HWND,)
        u.DestroyWindow.restype = wt.BOOL
        k.GlobalAlloc.argtypes = (wt.UINT, ctypes.c_size_t)
        k.GlobalAlloc.restype = wt.HGLOBAL
        k.GlobalLock.argtypes = (wt.HGLOBAL,)
        k.GlobalLock.restype = wt.LPVOID
        k.GlobalUnlock.argtypes = (wt.HGLOBAL,)
        k.GlobalUnlock.restype = wt.BOOL
        k.GlobalSize.argtypes = (wt.HGLOBAL,)
        k.GlobalSize.restype = ctypes.c_size_t
        k.GlobalFree.argtypes = (wt.HGLOBAL,)
        k.GlobalFree.restype = wt.HGLOBAL
        self._fmt_no_history = u.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
        self._fmt_no_cloud = u.RegisterClipboardFormatW("CanUploadToCloudClipboard")

    # --- 開閉 ----------------------------------------------------------
    def _open(self) -> wt.HWND:
        # 所有者ウィンドウ無し (NULL) だと SetClipboardData が失敗することがあると
        # ドキュメントにあるため、操作の間だけ表示しないウィンドウを作る（pyperclip と同じ方式）。
        hwnd = self._u.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
        for _ in range(self.open_retries):
            if self._u.OpenClipboard(hwnd):
                return hwnd
            time.sleep(self.open_retry_interval)
        if hwnd:
            self._u.DestroyWindow(hwnd)
        raise ClipboardError(f"クリップボードを開けませんでした (error={ctypes.get_last_error()})")

    def _close(self, hwnd) -> None:
        self._u.CloseClipboard()
        if hwnd:
            self._u.DestroyWindow(hwnd)

    # --- 低レベル ------------------------------------------------------
    def _read_hglobal(self, handle) -> Optional[bytes]:
        size = self._k.GlobalSize(handle)
        if not size:
            return None
        ptr = self._k.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.string_at(ptr, size)
        finally:
            self._k.GlobalUnlock(handle)

    def _set_bytes(self, fmt: int, data: bytes) -> bool:
        size = max(len(data), 1)
        h = self._k.GlobalAlloc(GMEM_MOVEABLE, size)
        if not h:
            return False
        ptr = self._k.GlobalLock(h)
        if not ptr:
            self._k.GlobalFree(h)
            return False
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            self._k.GlobalUnlock(h)
        if not self._u.SetClipboardData(fmt, h):
            # 成功時は所有権がシステムに移るので、失敗時だけ自分で解放する
            self._k.GlobalFree(h)
            return False
        return True

    def _mark_no_history(self) -> None:
        zero = (0).to_bytes(4, "little")
        if self._fmt_no_history:
            self._set_bytes(self._fmt_no_history, zero)
        if self._fmt_no_cloud:
            self._set_bytes(self._fmt_no_cloud, zero)

    # --- 公開 API ------------------------------------------------------
    def sequence_number(self) -> int:
        return int(self._u.GetClipboardSequenceNumber())

    def snapshot(self) -> ClipboardSnapshot:
        snap = ClipboardSnapshot()
        hwnd = self._open()
        try:
            fmt = self._u.EnumClipboardFormats(0)
            while fmt:
                if _skip_format(fmt):
                    snap.skipped.append(fmt)
                else:
                    handle = self._u.GetClipboardData(fmt)
                    data = self._read_hglobal(handle) if handle else None
                    if data is not None:
                        snap.items.append((fmt, data))
                    else:
                        snap.skipped.append(fmt)
                fmt = self._u.EnumClipboardFormats(fmt)
        finally:
            self._close(hwnd)
        return snap

    def set_text(self, text: str, exclude_from_history: bool = True) -> int:
        """テキストを書き込み、書き込み後のシーケンス番号を返す。"""
        data = (text + "\0").encode("utf-16-le")
        hwnd = self._open()
        try:
            if not self._u.EmptyClipboard():
                raise ClipboardError(f"EmptyClipboard に失敗 (error={ctypes.get_last_error()})")
            if not self._set_bytes(CF_UNICODETEXT, data):
                raise ClipboardError(f"SetClipboardData に失敗 (error={ctypes.get_last_error()})")
            if exclude_from_history:
                self._mark_no_history()
        finally:
            self._close(hwnd)
        return self.sequence_number()

    def get_text(self) -> Optional[str]:
        hwnd = self._open()
        try:
            handle = self._u.GetClipboardData(CF_UNICODETEXT)
            data = self._read_hglobal(handle) if handle else None
        finally:
            self._close(hwnd)
        if data is None:
            return None
        text = data.decode("utf-16-le", "replace")
        return text.split("\0", 1)[0]

    def restore(self, snap: ClipboardSnapshot, exclude_from_history: bool = True) -> None:
        hwnd = self._open()
        try:
            self._u.EmptyClipboard()
            present = set()
            for fmt, data in snap.items:
                if not self._set_bytes(fmt, data):
                    log.debug("クリップボード形式 %d の復元に失敗", fmt)
                present.add(fmt)
            # 元の内容をクリップボード履歴に重複登録しない
            if exclude_from_history and snap.items:
                if self._fmt_no_history and self._fmt_no_history not in present:
                    self._set_bytes(self._fmt_no_history, (0).to_bytes(4, "little"))
                if self._fmt_no_cloud and self._fmt_no_cloud not in present:
                    self._set_bytes(self._fmt_no_cloud, (0).to_bytes(4, "little"))
        finally:
            self._close(hwnd)
