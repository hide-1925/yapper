"""Whisper モデル（CTranslate2 形式）を models/ フォルダにダウンロードする。

★ ネットワークに接続するのはこのスクリプトだけです。アプリ本体（python -m yapper）は
  通信しません。オフラインの PC で使う場合は、ネットに繋がる PC でこれを実行し、
  できた models/ フォルダごとコピーしてください。

    python scripts/download_model.py                 # large-v3-turbo
    python scripts/download_model.py small           # 別のモデル
    python scripts/download_model.py large-v3-turbo --dest D:/whisper-models
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# faster-whisper の対応表（faster_whisper.utils._MODELS と同じ）の主なもの
REPOS = {
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large-v2": "Systran/faster-whisper-large-v2",
    "medium": "Systran/faster-whisper-medium",
    "small": "Systran/faster-whisper-small",
    "base": "Systran/faster-whisper-base",
    "tiny": "Systran/faster-whisper-tiny",
}
FILES = ["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.*"]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model", nargs="?", default="large-v3-turbo", help="モデル名 or Hugging Face のリポジトリ ID")
    ap.add_argument("--dest", default=str(ROOT / "models"), help="保存先フォルダ (既定: リポジトリの models/)")
    args = ap.parse_args()

    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        print("huggingface_hub が必要です（faster-whisper と一緒に入ります）: pip install -r requirements.txt")
        return 1

    repo = REPOS.get(args.model, args.model)
    name = args.model if args.model in REPOS else repo.split("/")[-1].removeprefix("faster-whisper-")
    if name == "turbo":
        name = "large-v3-turbo"
    out = Path(args.dest) / f"faster-whisper-{name}"
    print(f"{repo} を {out} にダウンロードします…")
    snapshot_download(repo, local_dir=str(out), allow_patterns=FILES)
    if not (out / "model.bin").exists():
        print("model.bin が見つかりません。ダウンロードに失敗した可能性があります。")
        return 1
    print("完了しました。config.yaml の asr.model に", repr(name), "を指定してください（既定は large-v3-turbo）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
