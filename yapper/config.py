"""設定ファイル (config.yaml) の読み込みと既定値。

設定は dataclass で定義し、YAML の値を既定値の上に重ねる。
未知のキーは警告だけ出して無視する（タイプミスに気付けるように）。
相対パスは設定ファイルのあるディレクトリを基準に解決する。
"""

from __future__ import annotations

import dataclasses
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Union

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000  # Whisper / Silero VAD とも 16kHz 前提
FRAME_SAMPLES = 512  # Silero VAD の 1 フレーム (32ms @16kHz)


@dataclass
class HotkeyConfig:
    # 押している間だけ録音するキーの組み合わせ。"+" 区切り。
    # 例: "ctrl+win", "ctrl+alt+space", "f13", "right_alt", "vk:0x87"
    combo: str = "ctrl+win"
    # 組み合わせに含まれる「修飾キー以外」のキー (例: space, f13) を
    # 他のアプリに渡さない。修飾キーは常に素通しする。
    suppress_non_modifier_keys: bool = True
    # 押し始めてからこの時間内に別のキーが押されたら、Windows のショートカット
    # (例: Ctrl+Win+D) を押そうとしたと見なして録音を取り消す。0 で無効。
    cancel_if_other_key_within_ms: int = 300
    # これより短い押下は誤操作として捨てる。
    min_hold_ms: int = 250
    # 押しっぱなしの事故に備えた録音時間の上限（秒）。
    max_record_seconds: float = 600.0


@dataclass
class AudioConfig:
    # 入力デバイス。null で既定のマイク。番号 or 名前の一部。
    device: Optional[Union[int, str]] = None
    # キーを離した後もこの時間だけ録音を続ける（語尾の取りこぼし防止）。
    tail_ms: int = 200
    # マイクのストリームを常時開いておく（開始直後の取りこぼしが減るが、
    # Windows のマイク使用中インジケーターが常に点灯する）。
    keep_stream_open: bool = False
    # keep_stream_open 時、キーを押す直前の音声をこの長さだけ含める。
    preroll_ms: int = 300


@dataclass
class VadConfig:
    # "silero"（推奨）または "energy"（音量しきい値の簡易版）
    engine: str = "silero"
    threshold: float = 0.5
    # 発話終了判定に使う下側しきい値。null なら threshold - 0.15。
    neg_threshold: Optional[float] = None
    # この長さの無音で文節を確定する（短いほど細かく速く出るが、認識精度は下がる）。
    min_silence_ms: int = 500
    # これより短い発話は雑音として捨てる。
    min_speech_ms: int = 250
    # 発話の前後に付ける余白。
    speech_pad_ms: int = 200
    # 文節がこの長さを超えたら、短い間 (soft_min_silence_ms) でも区切る。
    # 息継ぎの少ない長い話し方でも、話し終わりを待たずに少しずつ入力されるようにする。0 で無効。
    soft_max_segment_seconds: float = 8.0
    soft_min_silence_ms: int = 250
    # 無音が来なくてもこの長さで強制的に区切る（Whisper の窓は 30 秒）。
    max_segment_seconds: float = 20.0


@dataclass
class AsrConfig:
    # モデル名 (large-v3-turbo, small, ...) またはモデルのディレクトリへのパス。
    model: str = "large-v3-turbo"
    # モデル名指定時に探すディレクトリ。<model_dir>/faster-whisper-<model> などを探す。
    model_dir: str = "models"
    # "auto" (CUDA があれば GPU), "cuda", "cpu"
    device: str = "auto"
    # "auto" (GPU: float16 / CPU: int8) または CTranslate2 の compute_type
    compute_type: str = "auto"
    language: str = "ja"
    beam_size: int = 5
    cpu_threads: int = 0
    # 同じ録音内の直前の認識結果をプロンプトとして渡し、表記の一貫性を上げる。
    use_previous_text_as_prompt: bool = True
    previous_text_max_chars: int = 120
    # 常に先頭に付けるプロンプト（表記の癖や語彙を誘導したいとき）。
    initial_prompt: str = ""
    # 起動時に無音で 1 回推論して、GPU の初期化失敗を早めに検出する。
    warmup: bool = True
    # 無音時に Whisper が出しがちな定型文を捨てる。
    hallucination_filter: bool = True
    hallucination_phrases: list = field(
        default_factory=lambda: [
            "ご視聴ありがとうございました",
            "ご清聴ありがとうございました",
            "最後までご視聴いただきありがとうございました",
            "チャンネル登録よろしくお願いします",
            "チャンネル登録お願いします",
            "チャンネル登録をお願いします",
            "字幕視聴ありがとうございました",
            "Thank you for watching",
            "Thanks for watching",
        ]
    )
    no_speech_threshold: float = 0.6
    log_prob_threshold: float = -1.0


@dataclass
class OutputConfig:
    # 入力のしかた:
    #   "popup"  話している間は入力欄のそばのポップアップに表示し、キーを離して認識が
    #            終わったら全文をまとめて入力する（Esc で取り消し）
    #   "direct" 文節が確定するたびに、入力欄へ直接入力していく
    mode: str = "popup"
    # 区切った文節同士をつなぐ文字列。"auto" なら ja/zh は空、それ以外は空白。
    joiner: str = "auto"
    # 貼り付けに使うキー。"ctrl+v" が既定。端末などでは "shift+insert" も可。
    paste_shortcut: str = "ctrl+v"
    # 貼り付け後に元のクリップボード内容を戻す。
    restore_clipboard: bool = True
    # 貼り付けキー送出から復元までの待ち時間（貼り付け先アプリが読み終わるまで）。
    restore_delay_ms: int = 500
    # 一時的に入れたテキストを Windows のクリップボード履歴/クラウド同期に載せない。
    exclude_from_clipboard_history: bool = True
    # 録音中（ホットキーの修飾キーが押されたまま）に貼り付けるとき、修飾キーを
    # 一時的に離した状態にしてから貼り付け、後で押された状態に戻す。
    release_held_modifiers: bool = True


@dataclass
class PopupConfig:
    """output.mode: popup のときのポップアップの見た目。"""

    # 文字カーソルの位置が取れないアプリでは、マウスの位置に出す
    position: str = "caret"  # "caret"（文字カーソルの下） / "mouse"（マウスの下）
    font_size: int = 12  # pt
    max_width: int = 560  # 拡大率 100% のときのピクセル数（画面の拡大率に合わせて拡大）
    opacity: float = 0.94
    # 長くなったら末尾のこの文字数だけ表示する（入力されるのは全文）
    max_chars: int = 400


@dataclass
class FeedbackConfig:
    sounds: bool = True
    volume: float = 0.25


@dataclass
class LoggingConfig:
    level: str = "INFO"
    # ログファイルの置き場所（設定ファイルからの相対パス可）。空ならファイルに書かない。
    dir: str = "logs"
    # 認識結果の本文をログに残す（プライバシーが気になるなら false）。
    log_transcripts: bool = True


@dataclass
class PostprocessConfig:
    """フェーズ2（整形レイヤー）用。フェーズ1では enabled=false のみ対応。"""

    enabled: bool = False
    prompt_file: str = "prompts/format_ja.txt"
    dictionary_file: str = "dictionary.yaml"


@dataclass
class Config:
    hotkey: HotkeyConfig = field(default_factory=HotkeyConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    vad: VadConfig = field(default_factory=VadConfig)
    asr: AsrConfig = field(default_factory=AsrConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    popup: PopupConfig = field(default_factory=PopupConfig)
    feedback: FeedbackConfig = field(default_factory=FeedbackConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    postprocess: PostprocessConfig = field(default_factory=PostprocessConfig)
    # Python レベルで外部への通信を遮断する安全装置（ループバックのみ許可）。
    network_guard: bool = True

    # 読み込み時に決まる値（YAML には書かない）
    base_dir: Path = field(default_factory=Path.cwd)
    source_path: Optional[Path] = None
    warnings: list = field(default_factory=list)

    def resolve_path(self, p: Union[str, os.PathLike]) -> Path:
        path = Path(os.path.expandvars(os.path.expanduser(str(p))))
        if not path.is_absolute():
            path = self.base_dir / path
        return path

    @property
    def joiner(self) -> str:
        if self.output.joiner != "auto":
            return self.output.joiner
        return "" if self.asr.language in ("ja", "zh", "yue") else " "


_SECTION_TYPES = {f.name: f.type for f in dataclasses.fields(Config)}
_INTERNAL_FIELDS = {"base_dir", "source_path", "warnings"}


class ConfigError(ValueError):
    pass


def _coerce(value: Any, default: Any, key: str) -> Any:
    """既定値の型に合わせて値を軽く検証・変換する。"""
    if default is None or value is None:
        return value
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        raise ConfigError(f"{key}: true/false を指定してください（値: {value!r}）")
    if isinstance(default, int) and not isinstance(default, bool):
        if isinstance(value, bool):
            raise ConfigError(f"{key}: 数値を指定してください（値: {value!r}）")
        if isinstance(value, (int, float)):
            return int(value)
        raise ConfigError(f"{key}: 整数を指定してください（値: {value!r}）")
    if isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{key}: 数値を指定してください（値: {value!r}）")
        return float(value)
    if isinstance(default, str):
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return str(value)
        raise ConfigError(f"{key}: 文字列を指定してください（値: {value!r}）")
    if isinstance(default, list):
        if isinstance(value, list):
            return value
        raise ConfigError(f"{key}: リストを指定してください（値: {value!r}）")
    return value


def _apply_section(obj: Any, data: dict, section: str, warnings: list) -> None:
    known = {f.name: f for f in dataclasses.fields(obj)}
    for k, v in data.items():
        if k not in known:
            warnings.append(f"未知の設定キーを無視しました: {section}.{k}")
            continue
        current = getattr(obj, k)
        setattr(obj, k, _coerce(v, current, f"{section}.{k}"))


def config_from_dict(data: Optional[dict], base_dir: Optional[Path] = None) -> Config:
    cfg = Config()
    if base_dir is not None:
        cfg.base_dir = Path(base_dir)
    data = data or {}
    if not isinstance(data, dict):
        raise ConfigError("設定ファイルの最上位はマッピング（key: value）である必要があります")
    for key, value in data.items():
        if key in _INTERNAL_FIELDS or key not in _SECTION_TYPES:
            cfg.warnings.append(f"未知の設定キーを無視しました: {key}")
            continue
        current = getattr(cfg, key)
        if dataclasses.is_dataclass(current):
            if value is None:
                continue
            if not isinstance(value, dict):
                raise ConfigError(f"{key}: セクションはマッピングで指定してください")
            _apply_section(current, value, key, cfg.warnings)
        else:
            setattr(cfg, key, _coerce(value, current, key))
    _validate(cfg)
    return cfg


def _validate(cfg: Config) -> None:
    if cfg.vad.engine not in ("silero", "energy"):
        raise ConfigError("vad.engine は silero か energy を指定してください")
    if not 0.0 < cfg.vad.threshold < 1.0:
        raise ConfigError("vad.threshold は 0〜1 の間で指定してください")
    nt = cfg.vad.neg_threshold
    if nt is not None:
        if isinstance(nt, bool) or not isinstance(nt, (int, float)) or not 0.0 <= nt < cfg.vad.threshold:
            raise ConfigError("vad.neg_threshold は null か、0 以上 threshold 未満の数値で指定してください")
        cfg.vad.neg_threshold = float(nt)
    dev = cfg.audio.device
    if dev is not None and (isinstance(dev, bool) or not isinstance(dev, (int, str))):
        raise ConfigError("audio.device は null・番号・名前のいずれかで指定してください")
    if cfg.vad.max_segment_seconds < 2.0 or cfg.vad.max_segment_seconds > 29.0:
        raise ConfigError("vad.max_segment_seconds は 2〜29 秒で指定してください")
    if cfg.vad.soft_max_segment_seconds < 0:
        raise ConfigError("vad.soft_max_segment_seconds は 0 以上です（0 で無効）")
    if cfg.vad.soft_min_silence_ms <= 0:
        raise ConfigError("vad.soft_min_silence_ms は 1 以上です")
    if cfg.asr.device not in ("auto", "cuda", "cpu"):
        raise ConfigError("asr.device は auto / cuda / cpu のいずれかです")
    if cfg.asr.beam_size < 1:
        raise ConfigError("asr.beam_size は 1 以上です")
    if cfg.output.mode not in ("popup", "direct"):
        raise ConfigError("output.mode は popup か direct を指定してください")
    if cfg.popup.position not in ("caret", "mouse"):
        raise ConfigError("popup.position は caret か mouse を指定してください")
    if not 0.3 <= cfg.popup.opacity <= 1.0:
        raise ConfigError("popup.opacity は 0.3〜1.0 です")
    if not 6 <= cfg.popup.font_size <= 48:
        raise ConfigError("popup.font_size は 6〜48 です")
    if cfg.popup.max_width < 200:
        raise ConfigError("popup.max_width は 200 以上です")
    if cfg.output.restore_delay_ms < 0:
        raise ConfigError("output.restore_delay_ms は 0 以上です")
    if not 0.0 <= cfg.feedback.volume <= 1.0:
        raise ConfigError("feedback.volume は 0〜1 です")
    if cfg.postprocess.enabled:
        cfg.warnings.append("postprocess（整形レイヤー）はフェーズ2で実装予定のため、現在は無効として扱います")
        cfg.postprocess.enabled = False


def default_config_path() -> Path:
    """設定ファイルの既定の場所: カレント → リポジトリ直下 の順に config.yaml を探す。"""
    cwd = Path.cwd() / "config.yaml"
    if cwd.exists():
        return cwd
    repo = Path(__file__).resolve().parent.parent / "config.yaml"
    return repo


def load_config(path: Optional[Union[str, os.PathLike]] = None) -> Config:
    import yaml

    cfg_path = Path(path) if path else default_config_path()
    if not cfg_path.exists():
        if path:
            raise ConfigError(f"設定ファイルが見つかりません: {cfg_path}")
        cfg = config_from_dict({}, base_dir=cfg_path.parent)
        cfg.warnings.append(f"設定ファイル {cfg_path} が無いため既定値で起動します")
        return cfg
    with open(cfg_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    cfg = config_from_dict(data, base_dir=cfg_path.resolve().parent)
    cfg.source_path = cfg_path.resolve()
    return cfg
