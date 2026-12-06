"""ログ設定: 標準出力（あれば）＋ローテーションするファイル。"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Optional

from .config import Config

FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s %(threadName)-14s %(name)s: %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"


def setup_logging(cfg: Config, level: Optional[str] = None, console: bool = True) -> Optional[Path]:
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    lvl = getattr(logging, (level or cfg.logging.level).upper(), logging.INFO)
    root.setLevel(lvl)
    fmt = logging.Formatter(FORMAT, DATEFMT)

    # pythonw.exe で起動すると sys.stdout が None になる
    if console and sys.stdout is not None:
        try:
            sys.stdout.reconfigure(errors="replace")  # cp932 で表せない文字で落ちないように
        except Exception:  # noqa: BLE001
            pass
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)

    log_path = None
    if cfg.logging.dir:
        log_dir = cfg.resolve_path(cfg.logging.dir)
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / "yapper.log"
            fh = logging.handlers.RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError as e:
            logging.getLogger(__name__).warning("ログファイルを作れません: %s", e)
            log_path = None
    for noisy in ("faster_whisper", "PIL", "pystray"):
        logging.getLogger(noisy).setLevel(max(lvl, logging.WARNING))
    return log_path
