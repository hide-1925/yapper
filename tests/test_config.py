from pathlib import Path

import pytest

from yapper.config import ConfigError, config_from_dict, load_config

ROOT = Path(__file__).resolve().parent.parent


def test_defaults():
    cfg = config_from_dict({})
    assert cfg.hotkey.combo == "ctrl+win"
    assert cfg.asr.model == "large-v3-turbo"
    assert cfg.asr.language == "ja"
    assert cfg.joiner == ""
    assert cfg.network_guard is True


def test_repository_config_loads_without_warnings():
    cfg = load_config(ROOT / "config.yaml")
    assert cfg.warnings == []
    assert cfg.hotkey.combo == "ctrl+win"
    assert cfg.asr.model == "large-v3-turbo"
    assert cfg.asr.language == "ja"
    assert cfg.output.restore_clipboard is True
    assert cfg.base_dir == ROOT


def test_override_and_coercion(tmp_path):
    cfg = config_from_dict({"vad": {"min_silence_ms": 400.0, "threshold": 0.6}, "asr": {"language": "en"}}, tmp_path)
    assert cfg.vad.min_silence_ms == 400 and isinstance(cfg.vad.min_silence_ms, int)
    assert cfg.vad.threshold == 0.6
    assert cfg.joiner == " "
    assert cfg.resolve_path("models") == tmp_path / "models"


def test_unknown_keys_warn():
    cfg = config_from_dict({"hotkey": {"combo": "f13", "typo": 1}, "nonsense": 2})
    assert cfg.hotkey.combo == "f13"
    assert any("hotkey.typo" in w for w in cfg.warnings)
    assert any("nonsense" in w for w in cfg.warnings)


@pytest.mark.parametrize(
    "data",
    [
        {"vad": {"threshold": 1.5}},
        {"vad": {"engine": "webrtc"}},
        {"asr": {"device": "gpu"}},
        {"hotkey": {"min_hold_ms": "long"}},
        {"output": {"restore_clipboard": "yes"}},
        {"vad": {"max_segment_seconds": 40}},
        {"vad": {"neg_threshold": "low"}},
        {"hotkey": "ctrl"},
    ],
)
def test_invalid_values(data):
    with pytest.raises(ConfigError):
        config_from_dict(data)


def test_postprocess_is_forced_off_in_phase1():
    cfg = config_from_dict({"postprocess": {"enabled": True}})
    assert cfg.postprocess.enabled is False
    assert cfg.warnings


def test_missing_explicit_config_is_error(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.yaml")
