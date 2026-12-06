"""マイク入力（sounddevice / PortAudio）。

マイクから 16kHz mono float32 を取り出し、VAD の 1 フレーム (512 サンプル) ずつ
コールバックに渡す。デバイスが 16kHz を受け付けない場合は既定のサンプルレートで
開き、自前のストリーミング・リサンプラで 16kHz に変換する。
"""

from __future__ import annotations

import collections
import logging
import threading
from typing import Callable, Optional, Union

import numpy as np

from .config import FRAME_SAMPLES, SAMPLE_RATE, AudioConfig

log = logging.getLogger(__name__)

FrameCallback = Callable[[np.ndarray], None]


class StreamingResampler:
    """ブロック単位で連続的に使えるリサンプラ。

    ダウンサンプリング時は窓関数法の FIR ローパスで折り返し雑音を抑えてから
    線形補間する。ブロック境界をまたいでもフィルタ状態と位相を引き継ぐ。
    """

    def __init__(self, src_rate: float, dst_rate: float = SAMPLE_RATE, taps: int = 63):
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError("sample rate must be positive")
        self.src_rate = float(src_rate)
        self.dst_rate = float(dst_rate)
        self.step = self.src_rate / self.dst_rate  # 出力 1 サンプルあたりの入力サンプル数
        self._h: Optional[np.ndarray] = None
        if self.src_rate > self.dst_rate:
            cutoff = 0.5 * self.dst_rate / self.src_rate * 0.9  # cycles/sample
            n = np.arange(taps) - (taps - 1) / 2.0
            h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.hamming(taps)
            self._h = (h / h.sum()).astype(np.float64)
            self._hist = np.zeros(taps - 1, dtype=np.float64)
        self._buf = np.zeros(0, dtype=np.float64)
        self._pos = 0.0

    @property
    def passthrough(self) -> bool:
        return self.src_rate == self.dst_rate

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64).reshape(-1)
        if self.passthrough:
            return x.astype(np.float32)
        if self._h is not None:
            joined = np.concatenate([self._hist, x])
            y = np.convolve(joined, self._h, mode="valid")
            self._hist = joined[-(len(self._h) - 1):]
        else:
            y = x
        buf = np.concatenate([self._buf, y])
        last = len(buf) - 1
        if last < self._pos:
            self._buf = buf
            return np.zeros(0, dtype=np.float32)
        n = int(np.floor((last - self._pos) / self.step)) + 1
        idx = self._pos + self.step * np.arange(n)
        out = np.interp(idx, np.arange(len(buf)), buf)
        next_pos = self._pos + self.step * n
        drop = int(np.floor(next_pos))
        drop = min(drop, len(buf))
        self._buf = buf[drop:]
        self._pos = next_pos - drop
        return out.astype(np.float32)


class FrameAssembler:
    """任意長のサンプル列を固定長フレームに切り揃える。"""

    def __init__(self, frame_samples: int = FRAME_SAMPLES):
        self.frame_samples = frame_samples
        self._pending = np.zeros(0, dtype=np.float32)

    def push(self, x: np.ndarray) -> list:
        if len(x) == 0:
            return []
        data = np.concatenate([self._pending, x.astype(np.float32, copy=False)])
        n = len(data) // self.frame_samples
        frames = [data[i * self.frame_samples:(i + 1) * self.frame_samples].copy() for i in range(n)]
        self._pending = data[n * self.frame_samples:]
        return frames

    def flush(self) -> list:
        """端数をゼロ詰めして 1 フレームにして返す。"""
        if len(self._pending) == 0:
            return []
        frame = np.zeros(self.frame_samples, dtype=np.float32)
        frame[: len(self._pending)] = self._pending
        self._pending = np.zeros(0, dtype=np.float32)
        return [frame]

    def reset(self) -> None:
        self._pending = np.zeros(0, dtype=np.float32)


def resolve_input_device(device: Optional[Union[int, str]]) -> Optional[int]:
    """設定のデバイス指定（番号 or 名前の一部）を PortAudio のデバイス番号にする。"""
    if device is None or device == "":
        return None
    import sounddevice as sd

    if isinstance(device, int):
        return device
    text = str(device).strip()
    if text.isdigit():
        return int(text)
    needle = text.lower()
    for idx, info in enumerate(sd.query_devices()):
        if info.get("max_input_channels", 0) > 0 and needle in info["name"].lower():
            return idx
    raise ValueError(f"入力デバイスが見つかりません: {device!r}（`python -m yapper devices` で一覧を確認）")


def list_input_devices() -> str:
    import sounddevice as sd

    lines = []
    default_in = sd.default.device[0] if sd.default.device else None
    hostapis = sd.query_hostapis()
    for idx, info in enumerate(sd.query_devices()):
        if info.get("max_input_channels", 0) <= 0:
            continue
        mark = "*" if idx == default_in else " "
        api = hostapis[info["hostapi"]]["name"]
        lines.append(
            f"{mark} {idx:3d}: {info['name']} [{api}] "
            f"{int(info['default_samplerate'])}Hz ch={info['max_input_channels']}"
        )
    return "\n".join(lines) if lines else "(入力デバイスがありません)"


class MicrophoneRecorder:
    """マイクから 16kHz mono のフレームを取り出してコールバックに渡す。

    on_frame は PortAudio のコールバックスレッドから呼ばれるので、
    重い処理をしてはいけない（キューに積むだけにすること）。
    """

    def __init__(self, cfg: AudioConfig, on_frame: FrameCallback):
        self.cfg = cfg
        self.on_frame = on_frame
        self._lock = threading.Lock()  # フレーム処理用（コールバックと共有）
        self._stream_lock = threading.Lock()  # ストリームの開閉用
        self._stream = None
        self._resampler: Optional[StreamingResampler] = None
        self._assembler = FrameAssembler()
        self._active = False  # True の間だけ on_frame に渡す
        self._preroll: collections.deque = collections.deque(
            maxlen=max(1, int(cfg.preroll_ms / 1000 * SAMPLE_RATE / FRAME_SAMPLES))
        )
        self.overflows = 0
        self.stream_rate: Optional[float] = None

    # --- ストリーム管理 -------------------------------------------------
    def _open_stream(self) -> None:
        import sounddevice as sd

        device = resolve_input_device(self.cfg.device)
        last_err: Optional[Exception] = None
        rates = [float(SAMPLE_RATE)]
        try:
            info = sd.query_devices(device, "input")  # device=None なら既定の入力デバイス
            default_rate = float(info["default_samplerate"])
            if default_rate != SAMPLE_RATE:
                rates.append(default_rate)
        except Exception as e:  # noqa: BLE001
            log.debug("デバイス情報の取得に失敗: %s", e)
        for rate in rates:
            # コールバックが走り出す前にリサンプラを用意しておく
            self._resampler = StreamingResampler(rate, SAMPLE_RATE)
            stream = None
            try:
                blocksize = int(round(FRAME_SAMPLES * rate / SAMPLE_RATE))
                stream = sd.InputStream(
                    samplerate=rate,
                    channels=1,
                    dtype="float32",
                    blocksize=blocksize,
                    device=device,
                    callback=self._callback,
                )
                stream.start()
            except Exception as e:  # noqa: BLE001
                if stream is not None:  # 開けたが開始できなかった場合はデバイスを掴んだままにしない
                    try:
                        stream.close()
                    except Exception:  # noqa: BLE001
                        pass
                last_err = e
                log.debug("%sHz での入力ストリームを開けませんでした: %s", rate, e)
                continue
            self._stream = stream
            self.stream_rate = rate
            if rate != SAMPLE_RATE:
                log.info("マイクを %dHz で開き、16kHz に変換します", int(rate))
            return
        raise RuntimeError(f"マイクを開けませんでした: {last_err}")

    def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

    def open_persistent(self) -> None:
        """keep_stream_open 用: 録音していない間もストリームを開いたままにする。"""
        with self._stream_lock:
            if self._stream is None:
                self._open_stream()

    def start(self) -> None:
        with self._stream_lock:
            with self._lock:
                self._assembler.reset()
                preroll = list(self._preroll) if self._stream is not None else []
                self._preroll.clear()
                self._active = True
                # 常時オープン時は直前の音声（プリロール）を先に渡す
                for frame in preroll:
                    self.on_frame(frame)
            if self._stream is None:
                try:
                    self._open_stream()
                except Exception:
                    with self._lock:
                        self._active = False
                    raise

    def stop(self) -> None:
        """録音を止め、端数フレームを吐き出す。戻った後に on_frame は呼ばれない。"""
        with self._stream_lock:
            if not self.cfg.keep_stream_open:
                # フレーム用ロックを持たずに止める（コールバックとのデッドロック防止）
                self._close_stream()
            with self._lock:
                self._active = False
                frames = self._assembler.flush()
            for frame in frames:
                self.on_frame(frame)

    def close(self) -> None:
        with self._stream_lock:
            with self._lock:
                self._active = False
            self._close_stream()

    # --- PortAudio コールバック ----------------------------------------
    def _callback(self, indata, frames, time_info, status) -> None:  # noqa: ARG002
        if status and status.input_overflow:
            self.overflows += 1
        mono = indata[:, 0] if indata.ndim == 2 else indata
        resampler = self._resampler
        samples = resampler.process(mono) if resampler is not None else mono
        with self._lock:
            if self._active:
                for frame in self._assembler.push(samples):
                    self.on_frame(frame)
            elif self.cfg.keep_stream_open:
                # 録音していない間はプリロール用に最新の数フレームだけ保持
                pre = self._assembler.push(samples)
                self._preroll.extend(pre)


def load_audio_file(path: str) -> np.ndarray:
    """音声ファイルを 16kHz mono float32 で読み込む（シミュレーション・診断用）。

    WAV (PCM 16/24/32bit, float32) は標準ライブラリで読む。それ以外の形式は
    faster-whisper の decode_audio (PyAV) に任せる。
    """
    import wave

    if str(path).lower().endswith(".wav"):
        try:
            with wave.open(str(path), "rb") as w:
                ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
                raw = w.readframes(n)
        except wave.Error:
            raw = None  # float WAV など wave が読めない形式は PyAV へ
        if raw is not None:
            if width == 2:
                x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
            elif width == 3:
                b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
                v = (b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16))
                v = np.where(v >= 1 << 23, v - (1 << 24), v)
                x = v.astype(np.float32) / float(1 << 23)
            elif width == 4:
                x = np.frombuffer(raw, dtype="<i4").astype(np.float32) / float(1 << 31)
            elif width == 1:
                x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
            else:
                raise ValueError(f"未対応の WAV 形式です (sampwidth={width})")
            if ch > 1:
                x = x.reshape(-1, ch).mean(axis=1)
            return StreamingResampler(rate, SAMPLE_RATE).process(x)
    from faster_whisper import decode_audio

    return decode_audio(str(path), sampling_rate=SAMPLE_RATE).astype(np.float32)
