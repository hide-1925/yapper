"""コマンドライン入口。

  python -m yapper                 常駐（タスクトレイ）で起動
  python -m yapper run --no-tray   トレイ無し（コンソールにログ）で起動
  python -m yapper run --dry-run   貼り付けずに認識結果をコンソールに出す
  python -m yapper simulate FILE   音声ファイルをマイク入力の代わりに流して動作確認
  python -m yapper devices         入力デバイス一覧
  python -m yapper check           モデル・VAD・マイクの診断
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import List, Optional

from . import __version__
from .offline import apply_offline_env, install_network_guard

log = logging.getLogger("yapper")


def _load(args):
    from .config import ConfigError, load_config
    from .logutil import setup_logging

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"設定エラー: {e}", file=sys.stderr)
        raise SystemExit(2) from None
    if getattr(args, "model", None):
        cfg.asr.model = args.model
    if getattr(args, "device", None):
        cfg.asr.device = args.device
    if getattr(args, "no_log_file", False):
        cfg.logging.dir = ""
    log_path = setup_logging(cfg, args.log_level)
    if cfg.network_guard:
        install_network_guard()
    for w in cfg.warnings:
        log.warning(w)
    log.info("yapper %s 設定: %s", __version__, cfg.source_path or "(既定値)")
    if log_path:
        log.debug("ログファイル: %s", log_path)
    return cfg


# ----------------------------------------------------------------------------
def cmd_run(args) -> int:
    from .app import App, ensure_windows

    ensure_windows()
    cfg = _load(args)
    return App(cfg, use_tray=not args.no_tray, dry_run=args.dry_run).run()


def cmd_devices(args) -> int:  # noqa: ARG001
    from .audio import list_input_devices

    try:
        print(list_input_devices())
    except OSError as e:  # PortAudio が無い環境
        print(f"音声デバイスを列挙できません: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_check(args) -> int:
    import numpy as np

    from . import offline
    from .config import FRAME_SAMPLES, SAMPLE_RATE
    from .transcriber import WhisperTranscriber
    from .vad import create_vad

    cfg = _load(args)
    ok = True
    tr = None
    print(f"オフラインガード: {'有効' if offline.guard_installed() else '無効'}")
    try:
        t0 = time.perf_counter()
        tr = WhisperTranscriber(cfg)
        print(f"モデル: {tr.model_path}\n  デバイス: {tr.device} / {tr.compute_type}  読み込み {time.perf_counter() - t0:.1f}s")
    except Exception as e:  # noqa: BLE001
        print(f"モデル: NG\n  {e}")
        ok = False
    try:
        vad = create_vad(cfg.vad)
        vad(np.zeros(FRAME_SAMPLES, dtype=np.float32))
        print(f"VAD: OK ({cfg.vad.engine})")
    except Exception as e:  # noqa: BLE001
        print(f"VAD: NG ({e})")
        ok = False
    if args.mic_seconds > 0:
        try:
            from .audio import MicrophoneRecorder

            frames: List[np.ndarray] = []
            rec = MicrophoneRecorder(cfg.audio, on_frame=frames.append)
            print(f"マイク: {args.mic_seconds:.0f} 秒録音します。何か話してください…")
            rec.start()
            time.sleep(args.mic_seconds)
            rec.stop()
            rec.close()
            audio = np.concatenate(frames) if frames else np.zeros(1, dtype=np.float32)
            peak = float(np.max(np.abs(audio)))
            rms_db = 20 * np.log10(float(np.sqrt(np.mean(audio ** 2))) + 1e-9)
            print(f"マイク: OK ({rec.stream_rate:.0f}Hz → 16kHz, {len(audio) / SAMPLE_RATE:.1f}s, peak={peak:.2f}, RMS={rms_db:.0f}dBFS)")
            if peak < 0.01:
                print("  ※ 音がほとんど入っていません。入力デバイスやマイクのプライバシー設定を確認してください。")
            elif tr is not None:
                res = tr.transcribe(audio)
                print(f"  認識結果: {res.text or '(なし)'}  ({res.elapsed_s:.2f}s)")
        except Exception as e:  # noqa: BLE001
            print(f"マイク: NG ({e})")
            ok = False
    print("診断結果:", "OK" if ok else "問題あり")
    return 0 if ok else 1


def cmd_simulate(args) -> int:
    """音声ファイルを 32ms ずつ（既定では実時間で）流し、マイク入力時と同じ経路で認識する。"""
    import numpy as np

    from .config import FRAME_SAMPLES, SAMPLE_RATE
    from .inserter import ConsoleSink
    from .pipeline import DictationEngine
    from .textproc import build_processors
    from .transcriber import WhisperTranscriber
    from .vad import create_vad

    from .audio import load_audio_file

    cfg = _load(args)
    audio = load_audio_file(str(args.audio))
    total_s = len(audio) / SAMPLE_RATE
    tr = WhisperTranscriber(cfg)
    sink = ConsoleSink(show_timing=True)
    engine = DictationEngine(cfg, tr, sink, create_vad(cfg.vad), processors=build_processors(cfg))
    engine.start()

    frame_dur = FRAME_SAMPLES / SAMPLE_RATE
    n_frames = int(np.ceil(len(audio) / FRAME_SAMPLES))
    padded = np.zeros(n_frames * FRAME_SAMPLES, dtype=np.float32)
    padded[: len(audio)] = audio
    print(f"--- {args.audio} ({total_s:.1f}s) を{'実時間で' if not args.fast else '高速で'}入力します ---")
    t0 = time.monotonic()
    engine.begin_session()
    for i in range(n_frames):
        engine.feed(padded[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES])
        if not args.fast:
            delay = t0 + (i + 1) * frame_dur - time.monotonic()
            if delay > 0:
                time.sleep(delay)
    released_at = time.monotonic()
    engine.end_session()
    engine.wait_idle(timeout=max(60.0, total_s * 10))
    done_at = time.monotonic()
    engine.stop()

    text = "".join(c.text for c in sink.chunks)
    print("--- 結果 ---")
    print(text)
    rows = []
    for c in sink.chunks:
        rows.append({
            "index": c.index,
            "start_s": round(c.segment.start_s, 3),
            "end_s": round(c.segment.end_s, 3),
            "reason": c.segment.reason,
            "emitted_at_s": round(c.emitted_at - t0, 3),
            "lag_after_segment_end_s": round(c.emitted_at - t0 - c.segment.end_s, 3),
            "asr_s": round(c.result.elapsed_s, 3),
            "text": c.text,
        })
    before_end = sum(1 for r in rows if r["emitted_at_s"] < total_s)
    from . import offline

    summary = {
        "network_guard": offline.guard_installed(),
        "network_attempts_blocked": offline.blocked_count(),
        "audio": str(args.audio),
        "audio_s": round(total_s, 3),
        "model": tr.model_path,
        "device": tr.device,
        "compute_type": tr.compute_type,
        "realtime": not args.fast,
        "segments": len(rows),
        "segments_emitted_before_audio_end": before_end,
        "release_to_done_s": round(done_at - released_at, 3),
        "text": text,
        "chunks": rows,
    }
    print(
        f"文節 {len(rows)} 個 / うち音声の終了前に確定したもの {before_end} 個 / "
        f"入力終了から全確定まで {done_at - released_at:.2f}s / デバイス {tr.device}"
    )
    if offline.guard_installed():
        print(f"オフラインガードが遮断した外部通信: {offline.blocked_count()} 件")
    if args.json:
        Path(args.json).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


# ----------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="yapper", description="完全オフラインの疑似ストリーミング音声入力")
    p.add_argument("--version", action="version", version=f"yapper {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", "-c", help="設定ファイル (既定: ./config.yaml)")
    common.add_argument("--log-level", help="DEBUG / INFO / WARNING")
    common.add_argument("--no-log-file", action="store_true", help="ログをファイルに書かない")
    sub = p.add_subparsers(dest="command")

    r = sub.add_parser("run", parents=[common], help="常駐して音声入力を受け付ける（既定）")
    r.add_argument("--no-tray", action="store_true", help="タスクトレイを使わない")
    r.add_argument("--dry-run", action="store_true", help="貼り付けずにコンソールへ出力")
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("simulate", parents=[common], help="音声ファイルで認識の流れを確認")
    s.add_argument("audio", type=Path)
    s.add_argument("--fast", action="store_true", help="実時間を待たずに流す")
    s.add_argument("--model", help="asr.model を上書き")
    s.add_argument("--device", choices=["auto", "cuda", "cpu"], help="asr.device を上書き")
    s.add_argument("--json", help="結果を JSON で保存")
    s.set_defaults(func=cmd_simulate)

    d = sub.add_parser("devices", parents=[common], help="入力デバイスの一覧")
    d.set_defaults(func=cmd_devices)

    c = sub.add_parser("check", parents=[common], help="モデル・VAD・マイクの診断")
    c.add_argument("--mic-seconds", type=float, default=3.0, help="マイクの試し録り秒数 (0 で省略)")
    c.add_argument("--model", help="asr.model を上書き")
    c.add_argument("--device", choices=["auto", "cuda", "cpu"], help="asr.device を上書き")
    c.set_defaults(func=cmd_check)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    apply_offline_env()  # faster_whisper / huggingface_hub を import する前に
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version"):
        argv = ["run"] + argv
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return int(args.func(args) or 0)
