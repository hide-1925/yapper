"""音声区間検出 (VAD)。

- SileroVAD: faster-whisper に同梱されている Silero VAD の ONNX モデルを
  onnxruntime で 1 フレーム (512 サンプル = 32ms) ずつストリーミング実行する。
  モデルは faster-whisper のパッケージ内にあるので追加ダウンロードは不要。
- EnergyVAD: 音量ベースの簡易 VAD（予備・テスト用）。
"""

from __future__ import annotations

import glob
import logging
import math
import os
from typing import Optional

import numpy as np

from .config import FRAME_SAMPLES, SAMPLE_RATE, VadConfig

log = logging.getLogger(__name__)

CONTEXT_SAMPLES = 64  # Silero v5 以降は直前 64 サンプルを文脈として前置する


def find_silero_model() -> str:
    """faster-whisper 同梱の Silero VAD の ONNX ファイルを探す。"""
    try:
        from faster_whisper.utils import get_assets_path
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("faster-whisper が見つかりません（Silero VAD のモデルが同梱されています）") from e
    candidates = sorted(glob.glob(os.path.join(get_assets_path(), "silero*vad*.onnx")))
    # 単一ファイル型（encoder/decoder 分割型ではない）を優先、新しい版を優先
    single = [c for c in candidates if "encoder" not in c and "decoder" not in c]
    if single:
        return single[-1]
    raise RuntimeError(f"Silero VAD の ONNX モデルが見つかりません: {get_assets_path()}")


class SileroVAD:
    """Silero VAD のストリーミング実行ラッパ。

    2 種類の ONNX 入出力形式に対応する:
      - faster-whisper 同梱 v6: input[N,576], h[1,1,128], c[1,1,128]
      - Silero 公式 v5/v6:      input[1,576], state[2,1,128], sr(int64)
    """

    def __init__(self, model_path: Optional[str] = None):
        import onnxruntime

        self.model_path = model_path or find_silero_model()
        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.log_severity_level = 4
        self._session = onnxruntime.InferenceSession(
            self.model_path, providers=["CPUExecutionProvider"], sess_options=opts
        )
        names = {i.name for i in self._session.get_inputs()}
        if {"input", "h", "c"} <= names:
            self._kind = "hc"
        elif {"input", "state", "sr"} <= names:
            self._kind = "state"
        else:
            raise RuntimeError(f"未対応の Silero VAD モデル形式です: inputs={sorted(names)}")
        self.reset()
        log.debug("Silero VAD を読み込みました: %s (%s)", os.path.basename(self.model_path), self._kind)

    def reset(self) -> None:
        self._context = np.zeros(CONTEXT_SAMPLES, dtype=np.float32)
        if self._kind == "hc":
            self._h = np.zeros((1, 1, 128), dtype=np.float32)
            self._c = np.zeros((1, 1, 128), dtype=np.float32)
        else:
            self._state = np.zeros((2, 1, 128), dtype=np.float32)

    def __call__(self, frame: np.ndarray) -> float:
        frame = np.asarray(frame, dtype=np.float32).reshape(-1)
        if len(frame) != FRAME_SAMPLES:
            raise ValueError(f"frame must be {FRAME_SAMPLES} samples")
        x = np.concatenate([self._context, frame])[None, :]
        self._context = frame[-CONTEXT_SAMPLES:].copy()
        if self._kind == "hc":
            out, self._h, self._c = self._session.run(None, {"input": x, "h": self._h, "c": self._c})
        else:
            out, self._state = self._session.run(
                None, {"input": x, "state": self._state, "sr": np.array(SAMPLE_RATE, dtype=np.int64)}
            )
        return float(np.asarray(out).reshape(-1)[0])


class EnergyVAD:
    """音量（dBFS）と雑音床の差から擬似的な発話確率を出す簡易 VAD。"""

    def __init__(self, margin_db: float = 12.0, slope_db: float = 3.0):
        self.margin_db = margin_db
        self.slope_db = slope_db
        self.reset()

    def reset(self) -> None:
        self._noise_db = -60.0

    def __call__(self, frame: np.ndarray) -> float:
        rms = float(np.sqrt(np.mean(np.square(frame, dtype=np.float64)) + 1e-12))
        db = 20 * math.log10(rms + 1e-9)
        # 雑音床は下がるときは速く、上がるときはゆっくり追従
        if db < self._noise_db:
            self._noise_db = 0.7 * self._noise_db + 0.3 * db
        else:
            self._noise_db = 0.995 * self._noise_db + 0.005 * db
        self._noise_db = max(self._noise_db, -90.0)
        x = (db - self._noise_db - self.margin_db) / self.slope_db
        return 1.0 / (1.0 + math.exp(-x))


def create_vad(cfg: VadConfig):
    if cfg.engine == "energy":
        return EnergyVAD()
    return SileroVAD()
