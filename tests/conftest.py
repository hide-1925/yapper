import sys
import threading
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from yapper.config import FRAME_SAMPLES, SAMPLE_RATE, config_from_dict  # noqa: E402
from yapper.transcriber import TranscriptResult  # noqa: E402

FRAME_SEC = FRAME_SAMPLES / SAMPLE_RATE


class LevelVAD:
    """フレームの平均振幅が閾値を超えたら発話とみなすテスト用 VAD。"""

    def __init__(self, level: float = 0.05):
        self.level = level
        self.resets = 0

    def reset(self):
        self.resets += 1

    def __call__(self, frame):
        return 0.95 if float(np.mean(np.abs(frame))) > self.level else 0.02


class ScriptedVAD:
    """あらかじめ決めた確率列を順に返すテスト用 VAD。"""

    def __init__(self, probs):
        self.probs = list(probs)
        self.i = 0

    def reset(self):
        pass

    def __call__(self, frame):
        p = self.probs[self.i] if self.i < len(self.probs) else 0.0
        self.i += 1
        return p


class FakeTranscriber:
    """音声の長さから決まる文字列を返す。呼び出しを記録する。"""

    def __init__(self, delay: float = 0.0, texts=None):
        self.delay = delay
        self.calls = []
        self.texts = list(texts) if texts else None
        self._lock = threading.Lock()

    def transcribe(self, audio, previous_text=""):
        import time

        with self._lock:
            n = len(self.calls)
            self.calls.append((len(audio), previous_text))
        if self.delay:
            time.sleep(self.delay)
        if self.texts is not None:
            text = self.texts[n] if n < len(self.texts) else ""
        else:
            text = f"文{n}。"
        return TranscriptResult(text=text, raw_text=text, elapsed_s=self.delay, audio_s=len(audio) / SAMPLE_RATE,
                                dropped_reason=None if text else "empty")


def tone_frames(seconds: float, amp: float = 0.3):
    n = int(round(seconds / FRAME_SEC))
    t = np.arange(FRAME_SAMPLES) / SAMPLE_RATE
    return [(amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32) for _ in range(n)]


def silence_frames(seconds: float):
    n = int(round(seconds / FRAME_SEC))
    return [np.zeros(FRAME_SAMPLES, dtype=np.float32) for _ in range(n)]


@pytest.fixture
def cfg():
    return config_from_dict({"logging": {"dir": ""}})
