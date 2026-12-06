"""認識結果の後処理レイヤー（フェーズ2の差し込み口）。

フェーズ1では何もしない（空のチェーン）。フェーズ2では次の処理器をここに追加する
予定（詳細は docs/phase2-design.md）:
  - UserDictionary: 読み → 表記の置換（固有名詞・専門用語）
  - LlmFormatter:  llama.cpp + Qwen 系でフィラー除去・句読点・誤変換修正

処理器は確定した文節ごとに順番に呼ばれる。例外が出たらその処理器は飛ばし、
元のテキストをそのまま使う（入力が止まらないことを優先する）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import List, Protocol

from .config import Config

log = logging.getLogger(__name__)


@dataclass
class ProcessContext:
    session_id: int
    index: int  # セッション内の文節番号
    previous_text: str  # 同じセッションで既に入力済みのテキスト
    language: str


class TextProcessor(Protocol):
    name: str

    def process(self, text: str, ctx: ProcessContext) -> str:  # pragma: no cover - interface
        ...


def build_processors(cfg: Config) -> List[TextProcessor]:
    """設定から処理器のチェーンを組み立てる。フェーズ1では常に空。"""
    if cfg.postprocess.enabled:  # config 側でフェーズ1では False に矯正済み
        log.warning("整形レイヤーは未実装です（フェーズ2）")
    return []


def run_processors(processors: List[TextProcessor], text: str, ctx: ProcessContext) -> str:
    for p in processors:
        try:
            text = p.process(text, ctx)
        except Exception:  # noqa: BLE001
            log.exception("後処理 %s で例外が発生したため、この処理を飛ばします", getattr(p, "name", p))
    return text
