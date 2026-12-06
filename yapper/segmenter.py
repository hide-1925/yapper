"""VAD の確率列から「文節（発話のまとまり）」を切り出すストリーミング状態機械。

録音中にフレームを 1 つずつ push すると、無音で区切りが確定した時点で
Segment を返す。話し終わり（キーを離す）を待たずに認識へ回せるので、
疑似ストリーミング入力になる。

区切りのルール（Silero の get_speech_timestamps と同等の考え方）:
- 確率 >= threshold で発話開始。直前 speech_pad_ms を含める。
- 確率 < neg_threshold が min_silence_ms 続いたら発話終了。後ろに speech_pad_ms を残す。
- min_speech_ms 未満の発話は雑音として捨てる。
- 発話が soft_max_segment_seconds を超えたら、soft_min_silence_ms の短い間でも区切る。
- max_segment_seconds を超えたら、後半で最も確率の低い位置で強制的に区切る
  （息継ぎの無い長い発話でも取りこぼさないため）。
"""

from __future__ import annotations

import collections
import math
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

import numpy as np

from .config import FRAME_SAMPLES, SAMPLE_RATE, VadConfig

FRAME_SEC = FRAME_SAMPLES / SAMPLE_RATE


@dataclass
class Segment:
    session_id: int
    index: int
    audio: np.ndarray
    start_s: float  # 録音開始からの位置（秒）
    end_s: float
    reason: str  # "silence" | "max_length" | "release"
    speech_frames: int
    cut_at: float = field(default_factory=time.monotonic)  # 区切りが確定した時刻

    @property
    def duration_s(self) -> float:
        return len(self.audio) / SAMPLE_RATE


class Segmenter:
    def __init__(self, vad: Callable[[np.ndarray], float], cfg: VadConfig, clock: Callable[[], float] = time.monotonic):
        self.vad = vad
        self.clock = clock
        self.threshold = cfg.threshold
        self.neg_threshold = cfg.neg_threshold if cfg.neg_threshold is not None else max(cfg.threshold - 0.15, 0.01)
        self.min_silence_frames = max(1, math.ceil(cfg.min_silence_ms / 1000 / FRAME_SEC))
        self.min_speech_frames = max(1, math.ceil(cfg.min_speech_ms / 1000 / FRAME_SEC))
        self.pad_frames = max(0, math.ceil(cfg.speech_pad_ms / 1000 / FRAME_SEC))
        self.max_frames = max(self.min_silence_frames + 2, int(cfg.max_segment_seconds / FRAME_SEC))
        if cfg.soft_max_segment_seconds > 0:
            self.soft_max_frames = int(cfg.soft_max_segment_seconds / FRAME_SEC)
            self.soft_min_silence_frames = min(
                self.min_silence_frames, max(1, math.ceil(cfg.soft_min_silence_ms / 1000 / FRAME_SEC))
            )
        else:
            self.soft_max_frames = self.max_frames + 1
            self.soft_min_silence_frames = self.min_silence_frames
        self.session_id = 0
        self._reset_state()

    # ------------------------------------------------------------------
    def _reset_state(self) -> None:
        self._n = 0  # セッション内のフレーム番号
        self._index = 0  # セッション内の Segment 番号
        self._pre: collections.deque = collections.deque(maxlen=max(1, self.pad_frames))
        self._clear_current()

    def _clear_current(self) -> None:
        self._triggered = False
        self._frames: List[np.ndarray] = []
        self._probs: List[float] = []
        self._seg_start = 0
        self._speech = 0
        self._silence_run = 0

    def start(self, session_id: int) -> None:
        self.session_id = session_id
        reset = getattr(self.vad, "reset", None)
        if reset is not None:
            reset()
        self._reset_state()

    @property
    def in_speech(self) -> bool:
        return self._triggered

    # ------------------------------------------------------------------
    def push(self, frame: np.ndarray) -> List[Segment]:
        p = float(self.vad(frame))
        idx = self._n
        self._n += 1
        if not self._triggered:
            if p >= self.threshold:
                self._triggered = True
                pre = list(self._pre) if self.pad_frames > 0 else []
                self._pre.clear()
                self._frames = [f for f, _ in pre] + [frame]
                self._probs = [q for _, q in pre] + [p]
                self._seg_start = idx - len(pre)
                self._speech = 1
                self._silence_run = 0
            elif self.pad_frames > 0:
                self._pre.append((frame, p))
            return []

        self._frames.append(frame)
        self._probs.append(p)
        if p >= self.threshold:
            self._speech += 1
            self._silence_run = 0
        elif self._silence_run > 0 or p < self.neg_threshold:
            self._silence_run += 1

        need = self.min_silence_frames
        if len(self._frames) - self._silence_run >= self.soft_max_frames:
            need = self.soft_min_silence_frames  # 長くなってきたら短い間でも区切る
        if self._silence_run >= need:
            return self._cut_on_silence()
        if len(self._frames) >= self.max_frames:
            return self._cut_on_max_length()
        return []

    def flush(self) -> List[Segment]:
        """録音終了時に呼ぶ。話している途中の分を確定させる。"""
        out: List[Segment] = []
        if self._triggered:
            keep = min(len(self._frames), len(self._frames) - self._silence_run + self.pad_frames)
            if self._speech >= self.min_speech_frames:
                out.append(self._make(self._frames[:keep], self._seg_start, "release", self._speech))
        self._clear_current()
        self._pre.clear()
        return out

    # ------------------------------------------------------------------
    def _make(self, frames: List[np.ndarray], start_idx: int, reason: str, speech: int) -> Segment:
        audio = np.concatenate(frames).astype(np.float32, copy=False)
        seg = Segment(
            session_id=self.session_id,
            index=self._index,
            audio=audio,
            start_s=start_idx * FRAME_SEC,
            end_s=(start_idx + len(frames)) * FRAME_SEC,
            reason=reason,
            speech_frames=speech,
            cut_at=self.clock(),
        )
        self._index += 1
        return seg

    def _cut_on_silence(self) -> List[Segment]:
        keep = min(len(self._frames), len(self._frames) - self._silence_run + self.pad_frames)
        out: List[Segment] = []
        if self._speech >= self.min_speech_frames:
            out.append(self._make(self._frames[:keep], self._seg_start, "silence", self._speech))
        trailing = list(zip(self._frames[keep:], self._probs[keep:]))
        self._clear_current()
        if self.pad_frames > 0:
            self._pre.extend(trailing)
        return out

    def _cut_on_max_length(self) -> List[Segment]:
        probs = np.asarray(self._probs, dtype=np.float32)
        # 約 100ms の移動平均で最も「静か」な位置を後半から探す
        k = 3
        smooth = np.convolve(probs, np.ones(k) / k, mode="same")
        lo = max(len(probs) // 2, 1)
        cut = lo + int(np.argmin(smooth[lo:]))
        cut = min(max(cut, 1), len(probs) - 1)
        head_probs = self._probs[:cut]
        head_speech = sum(1 for q in head_probs if q >= self.threshold)
        out: List[Segment] = []
        if head_speech >= self.min_speech_frames:
            out.append(self._make(self._frames[:cut], self._seg_start, "max_length", head_speech))
        # 残りを新しい発話区間として継続
        self._frames = self._frames[cut:]
        self._probs = self._probs[cut:]
        self._seg_start += cut
        self._speech = 0
        self._silence_run = 0
        for q in self._probs:
            if q >= self.threshold:
                self._speech += 1
                self._silence_run = 0
            elif self._silence_run > 0 or q < self.neg_threshold:
                self._silence_run += 1
        return out
