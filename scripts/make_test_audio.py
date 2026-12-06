"""動作確認用の日本語音声を合成する（開発用ツール）。

pyopenjtalk（Open JTalk、オフライン動作）で文ごとに音声を作り、指定した長さの
無音をはさんで 1 つの WAV にする。正解テキストも .txt で保存する。

    pip install pyopenjtalk-plus
    python scripts/make_test_audio.py out_dir

本体アプリの実行には不要。
"""

from __future__ import annotations

import sys
import wave
from pathlib import Path

import numpy as np

RATE = 48000

SHORT = [
    ("お疲れさまです。", 0.8),
    ("明日の会議の資料を送ります。", 0.8),
    ("内容の確認をお願いします。", 0.0),
]

LONG = [
    ("本日の打ち合わせの内容をまとめます。", 0.7),
    ("まず、来月のリリースに向けて、テスト計画を見直すことになりました。", 0.8),
    ("担当は田中さんと佐藤さんです。", 0.6),
    ("次に、問い合わせ対応の手順について、マニュアルを更新します。", 0.9),
    ("新しい手順では、受付から二十四時間以内に一次回答を返すことを目標にします。", 0.7),
    ("最後に、次回の打ち合わせは来週の水曜日、午後三時からです。", 0.6),
    ("資料は前日までに共有してください。", 0.8),
    ("以上です。", 0.0),
]


def _trim(x, thresh=0.01):
    idx = np.nonzero(np.abs(x) > thresh)[0]
    return x[idx[0]:idx[-1] + 1] if len(idx) else x


def synth(sentences, gap_scale=1.0, noise_db=-55.0, seed=0, trim=False):
    import pyopenjtalk

    rng = np.random.default_rng(seed)
    parts = [np.zeros(int(RATE * 0.5))]
    for text, gap in sentences:
        x, sr = pyopenjtalk.tts(text)
        assert sr == RATE
        x = x / 32768.0 * 0.8
        parts.append(_trim(x) if trim else x)
        parts.append(np.zeros(int(RATE * gap * gap_scale)))
    parts.append(np.zeros(int(RATE * 0.6)))
    y = np.concatenate(parts)
    y = y + rng.standard_normal(len(y)) * (10 ** (noise_db / 20))
    return np.clip(y, -1, 1)


def write(path: Path, y: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((y * 32767).astype("<i2").tobytes())


def main(out_dir: str) -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    cases = {
        "short": (SHORT, 1.0, False),
        "long": (LONG, 1.0, False),
        # 文の間の無音を 0.12 秒程度に詰め、息継ぎの少ない長い発話を模擬する
        "nopause": (LONG, 0.15, False),
        # 文頭・文末の無音も削って文同士をほぼ密着させる（無音で区切れず、最大長での強制分割になる）
        "continuous": (LONG, 0.05, True),
    }
    for name, (sents, scale, trim) in cases.items():
        y = synth(sents, gap_scale=scale, trim=trim)
        write(out / f"{name}.wav", y)
        (out / f"{name}.txt").write_text("".join(t for t, _ in sents), encoding="utf-8")
        print(f"{name}.wav  {len(y) / RATE:.1f}s")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "test_audio")
