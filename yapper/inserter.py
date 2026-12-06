"""確定テキストをフォーカス中のアプリへ入力する出力先 (sink)。

PasteInserter の手順（専用スレッドで順番に処理）:
  1. 現在のクリップボードを退避（直前の貼り付けから続けて貼る場合は退避済みのものを使う）
  2. テキストをクリップボードに書き込む
  3. Ctrl+V を送る（録音中に押されている修飾キーは一時的に離す → win32/keys.py）
  4. restore_delay_ms 待つ。その間に次の文節が届いたら、まとめて続けて貼る
  5. 他のアプリがクリップボードを変更していなければ、元の内容を復元する

4 の待ちは「貼り付け先アプリがクリップボードを読み終える前に中身を差し替えない」ため。
次の貼り付けも同じ理由で、直前の貼り付けから restore_delay_ms 以上空けてから行う。
"""

from __future__ import annotations

import collections
import logging
import queue
import sys
import threading
import time
from typing import Callable, List, Optional, Protocol, Sequence

from .config import OutputConfig
from .pipeline import TextChunk

log = logging.getLogger(__name__)

_STOP = object()


class ClipboardBackend(Protocol):
    def snapshot(self): ...

    def set_text(self, text: str, exclude_from_history: bool = True) -> int: ...

    def sequence_number(self) -> int: ...

    def restore(self, snap, exclude_from_history: bool = True) -> None: ...


class KeyBackend(Protocol):
    def paste(self, paste_vks: Sequence[int], release_held: bool = True,
              physically_down: Optional[Callable[[int], bool]] = None) -> List[int]: ...

    def release_if_not_held(self, vks: Sequence[int], physically_down: Callable[[int], bool]) -> None: ...


class PasteInserter:
    def __init__(
        self,
        cfg: OutputConfig,
        clipboard: ClipboardBackend,
        keys: KeyBackend,
        paste_vks: Sequence[int],
        physically_down: Optional[Callable[[int], bool]] = None,
        log_transcripts: bool = True,
        on_inserted: Optional[Callable[[List[TextChunk], float], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg
        self.clipboard = clipboard
        self.keys = keys
        self.paste_vks = list(paste_vks)
        self.physically_down = physically_down
        self.log_transcripts = log_transcripts
        self.on_inserted = on_inserted
        self.clock = clock
        self._q: "queue.Queue" = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="yapper-paste", daemon=True)
        self._started = False
        self.pastes = 0
        self.restores = 0
        self.restore_skipped = 0
        self.failures = 0

    # --- TextSink ------------------------------------------------------
    def start(self) -> None:
        if not self._started:
            self._thread.start()
            self._started = True

    def emit(self, chunk: TextChunk) -> None:
        self._q.put(chunk)

    def end_session(self, session_id: int) -> None:  # noqa: ARG002 - 区切り情報は不要
        pass

    def close(self, timeout: float = 5.0) -> None:
        if self._started:
            self._q.put(_STOP)
            self._thread.join(timeout)

    def wait_empty(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._q.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return False

    # --- ワーカー ------------------------------------------------------
    def _run(self) -> None:
        pending: collections.deque = collections.deque()
        snap = None
        last_seq: Optional[int] = None
        stopping = False
        delay = self.cfg.restore_delay_ms / 1000.0
        while True:
            # 1. 貼り付ける分を集める（すぐ取り出せる分はまとめて 1 回で貼る）
            if not pending:
                if stopping:
                    break
                item = self._q.get()
                if item is _STOP:
                    break
                pending.append(item)
            while not stopping:
                try:
                    nxt = self._q.get_nowait()
                except queue.Empty:
                    break
                if nxt is _STOP:
                    stopping = True
                else:
                    pending.append(nxt)
            chunks = list(pending)
            pending.clear()

            # 2. 退避 → 書き込み → 貼り付け
            text = "".join(c.text for c in chunks)
            try:
                if self.cfg.restore_clipboard and (snap is None or self.clipboard.sequence_number() != last_seq):
                    snap = self.clipboard.snapshot()
                last_seq = self.clipboard.set_text(text, self.cfg.exclude_from_clipboard_history)
                restored = self.keys.paste(self.paste_vks, self.cfg.release_held_modifiers, self.physically_down)
                pasted_at = self.clock()
                self.pastes += 1
                if restored and self.physically_down is not None:
                    # 送出の直前に物理キーが離されていた場合に、押し直したキーが残らないようにする
                    self.keys.release_if_not_held(restored, self.physically_down)
                    time.sleep(0.03)
                    self.keys.release_if_not_held(restored, self.physically_down)
                latencies = ", ".join(f"s{c.session_id}#{c.index}:{pasted_at - c.segment.cut_at:.2f}s" for c in chunks)
                log.info("貼り付け %d 文字（区切り確定から %s）", len(text), latencies)
                if self.on_inserted is not None:
                    self.on_inserted(chunks, pasted_at)
            except Exception:  # noqa: BLE001
                self.failures += 1
                log.exception("貼り付けに失敗しました%s", f": {text!r}" if self.log_transcripts else "")
            finally:
                for _ in chunks:
                    self._q.task_done()

            # 3. 貼り付け先がクリップボードを読み終えるまで待つ。その間に届いた文節は続けて貼る。
            deadline = time.monotonic() + delay
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if stopping:
                    time.sleep(remaining)
                    break
                try:
                    nxt = self._q.get(timeout=remaining)
                except queue.Empty:
                    break
                if nxt is _STOP:
                    stopping = True
                else:
                    pending.append(nxt)
            if pending:
                continue  # 復元せずに続けて貼る（退避済みの内容は最後に戻す）

            # 4. 元のクリップボードを戻す
            snap, last_seq = self._restore(snap, last_seq)
        self._restore(snap, last_seq)

    def _restore(self, snap, last_seq):
        if snap is None:
            return None, None
        try:
            if self.clipboard.sequence_number() == last_seq:
                self.clipboard.restore(snap, self.cfg.exclude_from_clipboard_history)
                self.restores += 1
            else:
                self.restore_skipped += 1
                log.info("貼り付け後に他のアプリがクリップボードを変更したため、復元しませんでした")
        except Exception:  # noqa: BLE001
            log.exception("クリップボードの復元に失敗しました")
        return None, None


class ConsoleSink:
    """認識結果を標準出力に流す（シミュレーション / --dry-run 用）。"""

    def __init__(self, stream=None, show_timing: bool = True, clock: Callable[[], float] = time.monotonic):
        self.stream = stream or sys.stdout
        self.show_timing = show_timing
        self.clock = clock
        self.chunks: List[TextChunk] = []
        self.ended: List[int] = []
        self._lock = threading.Lock()

    def emit(self, chunk: TextChunk) -> None:
        with self._lock:
            self.chunks.append(chunk)
            if self.show_timing:
                seg = chunk.segment
                self.stream.write(
                    f"[s{chunk.session_id}#{chunk.index} {seg.start_s:6.2f}-{seg.end_s:6.2f}s {seg.reason:10s} "
                    f"認識 {chunk.result.elapsed_s:.2f}s] {chunk.text}\n"
                )
            else:
                self.stream.write(chunk.text)
            self.stream.flush()

    def end_session(self, session_id: int) -> None:
        with self._lock:
            self.ended.append(session_id)
            if not self.show_timing:
                self.stream.write("\n")
                self.stream.flush()

    def text_of(self, session_id: int) -> str:
        return "".join(c.text for c in self.chunks if c.session_id == session_id)
