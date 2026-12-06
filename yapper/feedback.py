"""録音開始・終了の短いフィードバック音。

Windows では winsound.PlaySound（非同期）で一時フォルダに書き出した WAV を鳴らす。
録音用の PortAudio ストリームとは独立しているので干渉しない。
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
import wave
from typing import Dict

import numpy as np

log = logging.getLogger(__name__)

_RATE = 44100


def _tone(freqs, dur_each: float, volume: float) -> np.ndarray:
    parts = []
    for f in freqs:
        t = np.arange(int(_RATE * dur_each)) / _RATE
        env = np.minimum(1.0, np.minimum(t, t[::-1]) / 0.008)  # 8ms のフェードでクリックノイズ防止
        parts.append(np.sin(2 * np.pi * f * t) * env)
    return (np.concatenate(parts) * volume).astype(np.float32)


def make_sounds(volume: float) -> Dict[str, np.ndarray]:
    return {
        "start": _tone([660, 990], 0.05, volume),
        "stop": _tone([990, 660], 0.05, volume),
        "cancel": _tone([330], 0.09, volume * 0.8),
        "error": _tone([220, 180], 0.12, volume),
    }


def _write_wav(path: str, samples: np.ndarray) -> None:
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_RATE)
        w.writeframes(pcm.tobytes())


class Feedback:
    def __init__(self, enabled: bool = True, volume: float = 0.25):
        self.enabled = enabled
        self._sounds = make_sounds(volume)
        self._paths: Dict[str, str] = {}
        self._lock = threading.Lock()
        if sys.platform == "win32":
            d = os.path.join(tempfile.gettempdir(), "yapper-sounds")
            os.makedirs(d, exist_ok=True)
            for name, s in self._sounds.items():
                p = os.path.join(d, f"{name}-{int(volume * 100)}.wav")
                if not os.path.exists(p):
                    _write_wav(p, s)
                self._paths[name] = p

    def play(self, name: str) -> None:
        if not self.enabled:
            return
        try:
            if sys.platform == "win32":
                import winsound

                winsound.PlaySound(self._paths[name], winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            else:
                import sounddevice as sd

                with self._lock:
                    sd.play(self._sounds[name], _RATE)
        except Exception as e:  # noqa: BLE001
            log.debug("フィードバック音を鳴らせませんでした: %s", e)
