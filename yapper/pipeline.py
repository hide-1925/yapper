"""録音 → VAD で文節に区切る → Whisper で認識 → 出力 の流れを担うエンジン。

スレッド構成:
  - 音声コールバック: feed() でフレームをキューに積むだけ
  - VAD スレッド:     フレームを Segmenter に通し、確定した文節を認識キューへ
  - 認識スレッド:     文節を順番に Whisper にかけ、テキストを出力先 (sink) へ
認識スレッドは 1 本なので、文節は必ず話した順に出力される。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Protocol, Set

import numpy as np

from .config import Config
from .segmenter import Segment, Segmenter
from .textproc import ProcessContext, TextProcessor, run_processors
from .transcriber import TranscriptResult

log = logging.getLogger(__name__)


@dataclass
class TextChunk:
    session_id: int
    index: int
    text: str  # 文節のつなぎ文字（joiner）込み
    segment: Segment
    result: TranscriptResult
    emitted_at: float


class TextSink(Protocol):
    def emit(self, chunk: TextChunk) -> None: ...

    def end_session(self, session_id: int) -> None: ...


class Transcriber(Protocol):
    def transcribe(self, audio: np.ndarray, previous_text: str = "") -> TranscriptResult: ...


@dataclass
class _SessionEnd:
    session_id: int
    cancelled: bool
    ended_at: float


_STOP = object()


class DictationEngine:
    def __init__(
        self,
        cfg: Config,
        transcriber: Transcriber,
        sink: TextSink,
        vad,
        processors: Optional[List[TextProcessor]] = None,
        on_state: Optional[Callable[[str], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg
        self.transcriber = transcriber
        self.sink = sink
        self.processors = processors or []
        self.on_state = on_state
        self.clock = clock
        self.segmenter = Segmenter(vad, cfg.vad, clock=clock)
        self._frames_q: "queue.Queue" = queue.Queue()
        self._seg_q: "queue.Queue" = queue.Queue()
        self._lock = threading.Lock()
        self._notify_lock = threading.Lock()
        self._next_session = 1
        self._recording_session: Optional[int] = None
        self._busy: Set[int] = set()
        self._cancelled: Set[int] = set()
        self._texts: Dict[int, str] = {}
        self._stats: Dict[int, dict] = {}
        self._state = "idle"
        self._threads: List[threading.Thread] = []
        self.errors = 0

    # ------------------------------------------------------------------
    def start(self) -> None:
        for target, name in ((self._vad_loop, "yapper-vad"), (self._asr_loop, "yapper-asr")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self, timeout: float = 5.0) -> None:
        self._frames_q.put(_STOP)
        for t in self._threads:
            t.join(timeout)
        self._threads.clear()

    def wait_idle(self, timeout: float = 60.0) -> bool:
        """全セッションの処理が終わるまで待つ（テスト・シミュレーション用）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._busy and self._recording_session is None:
                    return True
            time.sleep(0.01)
        return False

    # --- 状態 ----------------------------------------------------------
    @property
    def state(self) -> str:
        return self._state

    def _update_state(self) -> None:
        # 判定と通知を 1 つのロックで直列化し、古い状態が後から通知されて表示が食い違うのを防ぐ。
        # on_state はすぐ戻る処理（トレイへの記録だけ）であること。
        with self._notify_lock:
            with self._lock:
                if self._recording_session is not None:
                    st = "recording"
                elif self._busy:
                    st = "transcribing"
                else:
                    st = "idle"
                changed = st != self._state
                self._state = st
            if changed and self.on_state is not None:
                try:
                    self.on_state(st)
                except Exception:  # noqa: BLE001
                    log.exception("状態通知でエラー")

    # --- 録音セッション --------------------------------------------------
    def begin_session(self) -> int:
        with self._lock:
            sid = self._next_session
            self._next_session += 1
            self._recording_session = sid
            self._busy.add(sid)
            self._texts[sid] = ""
            self._stats[sid] = {"t0": self.clock(), "chunks": 0, "chars": 0, "audio_s": 0.0, "asr_s": 0.0}
        self._frames_q.put(("start", sid))
        self._update_state()
        return sid

    def feed(self, frame: np.ndarray) -> None:
        sid = self._recording_session
        if sid is not None:
            self._frames_q.put(("frame", sid, frame))

    def end_session(self, cancel: bool = False) -> Optional[int]:
        with self._lock:
            sid = self._recording_session
            self._recording_session = None
            if sid is None:
                return None
            if cancel:
                self._cancelled.add(sid)
        self._frames_q.put(("end", sid, cancel, self.clock()))
        self._update_state()
        return sid

    def cancel(self, session_id: int) -> None:
        """キーを離した後（認識待ち）のセッションを取り消す。残りの文節は認識しない。

        出力先の end_session は呼ばれる（出力先側で取り消しを処理する）。録音中の取り消しは
        end_session(cancel=True) を使う。
        """
        with self._lock:
            if session_id in self._busy:
                self._cancelled.add(session_id)

    # --- VAD スレッド ----------------------------------------------------
    def _vad_loop(self) -> None:
        current: Optional[int] = None
        while True:
            item = self._frames_q.get()
            if item is _STOP:
                self._seg_q.put(_STOP)
                return
            try:
                kind = item[0]
                if kind == "start":
                    current = item[1]
                    self.segmenter.start(current)
                elif kind == "frame":
                    if item[1] != current:
                        continue
                    for seg in self.segmenter.push(item[2]):
                        self._seg_q.put(seg)
                elif kind == "end":
                    sid, cancel, ended_at = item[1], item[2], item[3]
                    if sid == current:
                        segs = self.segmenter.flush()
                        if not cancel:
                            for seg in segs:
                                self._seg_q.put(seg)
                        current = None
                    self._seg_q.put(_SessionEnd(sid, cancel, ended_at))
            except Exception:  # noqa: BLE001
                self.errors += 1
                log.exception("VAD 処理でエラー")

    # --- 認識スレッド ----------------------------------------------------
    def _asr_loop(self) -> None:
        while True:
            item = self._seg_q.get()
            if item is _STOP:
                return
            try:
                if isinstance(item, _SessionEnd):
                    self._finish_session(item)
                else:
                    self._handle_segment(item)
            except Exception:  # noqa: BLE001
                self.errors += 1
                log.exception("認識処理でエラー")
                if isinstance(item, _SessionEnd):
                    with self._lock:
                        self._busy.discard(item.session_id)
                    self._update_state()

    def _handle_segment(self, seg: Segment) -> None:
        sid = seg.session_id
        if sid in self._cancelled:
            return
        previous = self._texts.get(sid, "")
        started = self.clock()
        result = self.transcriber.transcribe(seg.audio, previous_text=previous)
        stats = self._stats.get(sid)
        if stats is not None:
            stats["audio_s"] += seg.duration_s
            stats["asr_s"] += result.elapsed_s
        text = result.text
        if text:
            ctx = ProcessContext(session_id=sid, index=seg.index, previous_text=previous, language=self.cfg.asr.language)
            text = run_processors(self.processors, text, ctx)
        log_text = self.cfg.logging.log_transcripts
        if not text:
            log.info(
                "文節 s%d#%d %.2fs (%s) を破棄: %s%s",
                sid, seg.index, seg.duration_s, seg.reason, result.dropped_reason or "empty",
                f" raw={result.raw_text!r}" if log_text and result.raw_text else "",
            )
            return
        out = (self.cfg.joiner + text) if previous else text
        self._texts[sid] = previous + out
        if stats is not None:
            stats["chunks"] += 1
            stats["chars"] += len(out)
        now = self.clock()
        log.info(
            "文節 s%d#%d 音声=%.2fs 区切り=%s 待ち=%.2fs 認識=%.2fs (RTF %.2f)%s",
            sid, seg.index, seg.duration_s, seg.reason, started - seg.cut_at, result.elapsed_s, result.rtf,
            f" 「{text}」" if log_text else "",
        )
        self.sink.emit(TextChunk(sid, seg.index, out, seg, result, now))

    def _finish_session(self, end: _SessionEnd) -> None:
        sid = end.session_id
        try:
            if not end.cancelled:
                self.sink.end_session(sid)
        finally:
            stats = self._stats.pop(sid, None)
            self._texts.pop(sid, None)
            with self._lock:
                self._busy.discard(sid)
                self._cancelled.discard(sid)
            if stats is not None and not end.cancelled:
                log.info(
                    "録音 s%d 完了: 文節=%d 文字=%d 発話=%.1fs 認識合計=%.1fs 離してから完了まで=%.2fs",
                    sid, stats["chunks"], stats["chars"], stats["audio_s"], stats["asr_s"], self.clock() - end.ended_at,
                )
            elif end.cancelled:
                log.info("録音 s%d は取り消されました", sid)
            self._update_state()
