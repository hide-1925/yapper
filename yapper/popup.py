"""ポップアップ方式の出力: 話している内容を入力欄のそばのポップアップに表示し、
キーを離して認識が終わったら全文をまとめて入力欄に入れる。

このモジュールは OS に依存しない部分（表示内容の管理、配置の計算）だけを持つ。
実際のウィンドウは yapper/win32/popup_window.py、文字カーソルの位置取得は
yapper/win32/caret.py。

流れ:
  begin(sid)            ホットキーを押した → ポップアップを出す（位置は別スレッドで調べる）
  emit(chunk)           文節が確定した → ポップアップの文章に追加
  recording_stopped()   キーを離した → 「認識中」表示
  end_session(sid)      最後の文節まで終わった → 全文を入力欄へ（inserter）、ポップアップを閉じる
  cancel()              Esc → 何も入力せずに閉じる
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Protocol, Set, Tuple

from .pipeline import TextChunk

log = logging.getLogger(__name__)

STATUS_LISTENING = "listening"
STATUS_TRANSCRIBING = "transcribing"
STATUS_EMPTY = "empty"


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


def place_popup(anchor: Rect, size: Tuple[int, int], work: Rect, gap: int = 6) -> Tuple[int, int]:
    """ポップアップの左上座標を決める（純粋関数・テスト対象）。

    文字カーソル（anchor）の下に左端をそろえて出す。下に入りきらなければ上に出す。
    画面（work: 作業領域）からはみ出さないように寄せる。
    """
    w, h = size
    x = anchor.left
    y = anchor.bottom + gap
    if y + h > work.bottom:
        above = anchor.top - gap - h
        y = above if above >= work.top else max(work.top, work.bottom - h)
    x = max(work.left, min(x, work.right - w))
    y = max(work.top, min(y, work.bottom - h))
    return x, y


def tail_text(text: str, max_chars: int) -> str:
    """長くなったら末尾だけ表示する。"""
    if max_chars > 0 and len(text) > max_chars:
        return "…" + text[-max_chars:]
    return text


class PopupView(Protocol):
    """ポップアップの表示部品。どのスレッドから呼んでもよいこと。"""

    def present(self, anchor: Optional[Rect], status: str, text: str) -> None: ...

    def update(self, status: str, text: str) -> None: ...

    def hide(self) -> None: ...


class TextInserter(Protocol):
    def emit(self, chunk: TextChunk) -> None: ...


class PopupSink:
    """パイプラインの出力先（TextSink）。ポップアップ表示と、確定後のまとめ入力を受け持つ。"""

    def __init__(
        self,
        view: PopupView,
        inserter: Optional[TextInserter],
        locate: Callable[[], Optional[Rect]],
        max_chars: int = 400,
        empty_hold_s: float = 1.2,
        log_transcripts: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.view = view
        self.inserter = inserter
        self.locate = locate
        self.max_chars = max_chars
        self.empty_hold_s = empty_hold_s
        self.log_transcripts = log_transcripts
        self.clock = clock
        self._lock = threading.Lock()
        self._current: Optional[int] = None  # ポップアップに表示中のセッション
        self._passive = False  # 「聞き取れませんでした」を表示中（取り消すものが無い）
        self._status: Dict[int, str] = {}
        self._texts: Dict[int, str] = {}
        self._last: Dict[int, TextChunk] = {}
        self._cancelled: Set[int] = set()
        self.inserted: list = []  # (session_id, text) 記録（テスト・ログ用）

    # --- 状態 ----------------------------------------------------------
    @property
    def active(self) -> bool:
        """Esc で取り消せる内容をポップアップに表示中か。"""
        return self._current is not None and not self._passive

    @property
    def current_session(self) -> Optional[int]:
        return self._current

    def _shown(self, sid: int) -> Tuple[str, str]:
        return self._status.get(sid, STATUS_LISTENING), tail_text(self._texts.get(sid, ""), self.max_chars)

    # --- コントローラ（録音制御）から ----------------------------------
    def begin(self, sid: int) -> None:
        with self._lock:
            self._current = sid
            self._passive = False
            self._status[sid] = STATUS_LISTENING
            self._texts[sid] = ""
        # 文字カーソル位置の取得は対象アプリの応答待ちになり得るので別スレッドで
        threading.Thread(target=self._present, args=(sid,), name="yapper-popup-locate", daemon=True).start()

    def _present(self, sid: int) -> None:
        try:
            anchor = self.locate()
        except Exception:  # noqa: BLE001
            log.debug("ポップアップの位置を取得できませんでした", exc_info=True)
            anchor = None
        with self._lock:
            if self._current != sid:
                return  # 取得している間に終わった／取り消された
            status, text = self._shown(sid)
            if self._passive:
                status, text = STATUS_EMPTY, ""
            self.view.present(anchor, status, text)

    def recording_stopped(self, sid: int) -> None:
        with self._lock:
            if sid not in self._texts:
                return
            self._status[sid] = STATUS_TRANSCRIBING
            if self._current == sid:
                self.view.update(*self._shown(sid))

    # --- パイプライン（TextSink）から -----------------------------------
    def emit(self, chunk: TextChunk) -> None:
        sid = chunk.session_id
        with self._lock:
            if sid in self._cancelled or sid not in self._texts:
                return
            self._texts[sid] += chunk.text
            self._last[sid] = chunk
            if self._current == sid:
                self.view.update(*self._shown(sid))

    def end_session(self, session_id: int) -> None:
        sid = session_id
        with self._lock:
            text = self._texts.pop(sid, None)
            last = self._last.pop(sid, None)
            self._status.pop(sid, None)
            if sid in self._cancelled:
                self._cancelled.discard(sid)
                return
            if text is None:
                return
            showing = self._current == sid
            if text:
                if showing:
                    self._current = None
                    self.view.hide()
                if self.inserter is not None and last is not None:
                    self.inserter.emit(TextChunk(sid, last.index, text, last.segment, last.result, self.clock()))
                self.inserted.append((sid, text))
            elif showing:
                self._passive = True
                self.view.update(STATUS_EMPTY, "")
        if text:
            log.info("入力 s%d: %d 文字%s", sid, len(text), f"「{text}」" if self.log_transcripts else "")
            return
        if showing:
            timer = threading.Timer(self.empty_hold_s, self._hide_if_current, args=(sid,))
            timer.daemon = True
            timer.start()

    def _hide_if_current(self, sid: int) -> None:
        with self._lock:
            if self._current == sid:
                self._current = None
                self.view.hide()

    # --- Esc -----------------------------------------------------------
    def cancel(self, sid: Optional[int] = None) -> Optional[int]:
        """表示中（または指定）のセッションを取り消す。取り消したセッション番号を返す。"""
        with self._lock:
            sid = self._current if sid is None else sid
            if sid is None:
                return None
            if sid in self._texts:
                self._cancelled.add(sid)
                self._texts[sid] = ""
            if self._current == sid:
                self._current = None
                self.view.hide()
        log.info("録音 s%d を取り消しました（Esc）", sid)
        return sid

    def forget(self, sid: int) -> None:
        """パイプライン側で取り消された（end_session が来ない）セッションの後始末。"""
        with self._lock:
            self._texts.pop(sid, None)
            self._last.pop(sid, None)
            self._status.pop(sid, None)
            self._cancelled.discard(sid)
            if self._current == sid:
                self._current = None
                self.view.hide()
