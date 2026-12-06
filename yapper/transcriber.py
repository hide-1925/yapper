"""faster-whisper による音声認識。

- モデルはローカルに置いたものだけを使う（local_files_only=True、ダウンロードしない）。
- device=auto のとき CUDA が使えれば GPU (float16)、だめなら CPU (int8) にフォールバック。
- Windows で pip の nvidia-cublas-cu12 / nvidia-cudnn-cu12 を入れている場合は、
  その DLL フォルダを自動で検索パスに追加する。
"""

from __future__ import annotations

import logging
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import numpy as np

from .config import SAMPLE_RATE, AsrConfig, Config

log = logging.getLogger(__name__)


class ModelNotFoundError(RuntimeError):
    pass


@dataclass
class TranscriptResult:
    text: str
    raw_text: str
    elapsed_s: float
    audio_s: float
    avg_logprob: Optional[float] = None
    no_speech_prob: Optional[float] = None
    dropped_reason: Optional[str] = None

    @property
    def rtf(self) -> float:
        return self.elapsed_s / self.audio_s if self.audio_s > 0 else 0.0


# ----------------------------------------------------------------------------
# CUDA DLL（Windows）
# ----------------------------------------------------------------------------
_dll_handles = []


def add_nvidia_dll_dirs() -> List[str]:
    """pip で入れた NVIDIA ライブラリ (cuBLAS / cuDNN) の bin を DLL 検索パスへ追加する。"""
    if sys.platform != "win32":
        return []
    added = []
    for base in list(sys.path):
        nvidia = Path(base) / "nvidia"
        if not nvidia.is_dir():
            continue
        for bin_dir in sorted(set(nvidia.glob("*/bin")) | set(nvidia.glob("*/*/bin"))):
            d = str(bin_dir)
            if d in added:
                continue
            try:
                _dll_handles.append(os.add_dll_directory(d))
            except OSError:
                continue
            # cuDNN は内部で LoadLibrary するので PATH にも足しておく
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            added.append(d)
    if added:
        log.debug("CUDA DLL フォルダを追加: %s", added)
    return added


# Windows 版 CTranslate2 が GPU 推論で読み込む DLL。見つからないまま CUDA で推論すると、
# 例外ではなくプロセスごと落ちることがあるので、事前に確かめてから CUDA を試す。
_CUDA_DLLS = ("cublas64_12.dll", "cublasLt64_12.dll", "cudnn_ops64_9.dll", "cudnn_cnn64_9.dll")


def _dll_loadable(name: str) -> bool:
    import ctypes

    try:
        ctypes.WinDLL(name)
        return True
    except OSError:
        pass
    for d in os.environ.get("PATH", "").split(os.pathsep):
        cand = Path(d) / name
        if d and cand.is_file():
            try:
                ctypes.WinDLL(str(cand))
                return True
            except OSError:
                return False
    return False


def missing_cuda_dlls() -> List[str]:
    """GPU 推論に必要な DLL のうち読み込めないもの（Windows 以外では常に空）。"""
    if sys.platform != "win32":
        return []
    return [name for name in _CUDA_DLLS if not _dll_loadable(name)]


def pick_cuda_compute_type(requested: str) -> str:
    if requested != "auto":
        return requested
    try:
        import ctranslate2

        supported = set(ctranslate2.get_supported_compute_types("cuda"))
    except Exception:  # noqa: BLE001
        return "float16"
    for ct in ("float16", "int8_float16", "int8_float32", "int8", "float32"):
        if ct in supported:
            return ct
    return "float32"


# ----------------------------------------------------------------------------
# モデルの場所
# ----------------------------------------------------------------------------
def _is_ct2_model_dir(p: Path) -> bool:
    return p.is_dir() and (p / "model.bin").exists()


def resolve_model_path(cfg: Config) -> str:
    """設定の asr.model をローカルのモデルディレクトリに解決する。見つからなければ例外。"""
    name = cfg.asr.model.strip()
    tried: List[str] = []

    direct = cfg.resolve_path(name)
    if _is_ct2_model_dir(direct):
        return str(direct)
    tried.append(str(direct))

    model_dir = cfg.resolve_path(cfg.asr.model_dir)
    for cand in (model_dir / f"faster-whisper-{name}", model_dir / name):
        if _is_ct2_model_dir(cand):
            return str(cand)
        tried.append(str(cand))

    # Hugging Face のキャッシュに既にあればそれを使う（ダウンロードはしない）
    try:
        from faster_whisper.utils import download_model

        path = download_model(name, local_files_only=True)
        if _is_ct2_model_dir(Path(path)):
            return path
    except Exception as e:  # noqa: BLE001
        tried.append(f"Hugging Face キャッシュ ({type(e).__name__})")

    raise ModelNotFoundError(
        "Whisper モデルが見つかりません。README の「モデルの配置」を参照してください。\n探した場所:\n  - "
        + "\n  - ".join(tried)
    )


# ----------------------------------------------------------------------------
# 幻聴（無音時の定型文）フィルタ
# ----------------------------------------------------------------------------
_PUNCT_RE = re.compile(r"[\s、。，．,.!?！？…・「」『』（）()\[\]【】♪]+")


def _normalize_for_match(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return _PUNCT_RE.sub("", text)


class HallucinationFilter:
    def __init__(self, phrases: List[str]):
        self._phrases = {_normalize_for_match(p) for p in phrases if p}

    def check(self, text: str) -> Optional[str]:
        norm = _normalize_for_match(text)
        if not norm:
            return "empty"
        if norm in self._phrases:
            return "hallucination_phrase"
        return None


_CJK_RE = r"　-ヿ㐀-䶿一-鿿豈-﫿＀-￯"
_CJK_SPACE_RE = re.compile(rf"(?<=[{_CJK_RE}])[ \t]+(?=[{_CJK_RE}])")


def clean_text(text: str, language: str) -> str:
    text = text.strip()
    text = re.sub(r"[ \t]+", " ", text)
    if language in ("ja", "zh", "yue"):
        # 日本語の文字同士の間に Whisper が入れる半角スペースを除く
        text = _CJK_SPACE_RE.sub("", text)
    return text


# ----------------------------------------------------------------------------
# Whisper
# ----------------------------------------------------------------------------
class WhisperTranscriber:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.acfg: AsrConfig = cfg.asr
        self.model_path = resolve_model_path(cfg)
        self.device = ""
        self.compute_type = ""
        self._filter = HallucinationFilter(self.acfg.hallucination_phrases) if self.acfg.hallucination_filter else None
        self._model = self._load()

    # --- 読み込み -----------------------------------------------------------
    def _candidates(self):
        want = self.acfg.device
        ct = self.acfg.compute_type
        cands = []
        if want in ("auto", "cuda"):
            add_nvidia_dll_dirs()
            n_cuda = 0
            try:
                import ctranslate2

                n_cuda = ctranslate2.get_cuda_device_count()
            except Exception as e:  # noqa: BLE001
                log.debug("CUDA デバイスの確認に失敗: %s", e)
            missing = missing_cuda_dlls() if (n_cuda > 0 or want == "cuda") else []
            if missing and want == "auto":
                log.warning(
                    "GPU 用の DLL が見つからないため CPU で動作します: %s "
                    "（`pip install -r requirements-gpu.txt` で入ります。asr.device: cuda なら確認を飛ばして試します）",
                    ", ".join(missing),
                )
            elif n_cuda > 0 or want == "cuda":
                if missing:
                    log.warning("GPU 用の DLL が見つかりませんが、asr.device: cuda の指定どおり試します: %s",
                                ", ".join(missing))
                cands.append(("cuda", pick_cuda_compute_type(ct)))
            elif want == "auto":
                log.info("CUDA 対応 GPU が見つからないため CPU で動作します")
        if want in ("auto", "cpu") or not cands:
            cands.append(("cpu", "int8" if ct == "auto" else ct))
        return cands

    def _load(self):
        from faster_whisper import WhisperModel

        errors = []
        for device, compute_type in self._candidates():
            t0 = time.perf_counter()
            try:
                model = WhisperModel(
                    self.model_path,
                    device=device,
                    compute_type=compute_type,
                    cpu_threads=self.acfg.cpu_threads,
                    local_files_only=True,
                )
                if self.acfg.warmup:
                    self._warmup(model)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{device}/{compute_type}: {e}")
                log.warning("モデルを %s/%s で読み込めませんでした: %s", device, compute_type, e)
                if self.acfg.device == "cuda":
                    break
                continue
            self.device, self.compute_type = device, compute_type
            log.info(
                "Whisper モデルを読み込みました: %s (%s, %s) %.1fs",
                Path(self.model_path).name, device, compute_type, time.perf_counter() - t0,
            )
            return model
        raise RuntimeError("Whisper モデルを読み込めませんでした:\n  " + "\n  ".join(errors))

    def _warmup(self, model) -> None:
        # GPU の初期化失敗（cuDNN 不足など）は最初の推論で表面化するため、起動時に 1 回流す
        rng = np.random.default_rng(0)
        audio = (rng.standard_normal(SAMPLE_RATE) * 1e-3).astype(np.float32)
        segments, _ = model.transcribe(audio, language=self.acfg.language, beam_size=1, without_timestamps=True)
        list(segments)

    # --- 推論 ---------------------------------------------------------------
    def build_prompt(self, previous_text: str) -> Optional[str]:
        parts = []
        if self.acfg.initial_prompt:
            parts.append(self.acfg.initial_prompt)
        if self.acfg.use_previous_text_as_prompt and previous_text:
            parts.append(previous_text[-self.acfg.previous_text_max_chars:])
        return "".join(parts) or None

    def transcribe(self, audio: np.ndarray, previous_text: str = "") -> TranscriptResult:
        t0 = time.perf_counter()
        segments, _info = self._model.transcribe(
            audio,
            language=self.acfg.language,
            beam_size=self.acfg.beam_size,
            initial_prompt=self.build_prompt(previous_text),
            condition_on_previous_text=False,
            without_timestamps=True,
            vad_filter=False,  # 区切りは自前の VAD 済み
            no_speech_threshold=self.acfg.no_speech_threshold,
            log_prob_threshold=self.acfg.log_prob_threshold,
        )
        segs = list(segments)
        elapsed = time.perf_counter() - t0
        raw = "".join(s.text for s in segs)
        text = clean_text(raw, self.acfg.language)
        result = TranscriptResult(
            text=text,
            raw_text=raw,
            elapsed_s=elapsed,
            audio_s=len(audio) / SAMPLE_RATE,
            avg_logprob=min((s.avg_logprob for s in segs), default=None),
            no_speech_prob=max((s.no_speech_prob for s in segs), default=None),
        )
        if self._filter is not None:
            reason = self._filter.check(text)
            if reason:
                result.dropped_reason = reason
                result.text = ""
        elif not text:
            result.dropped_reason = "empty"
        return result
