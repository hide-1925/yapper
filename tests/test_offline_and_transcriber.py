import os
import socket

import numpy as np
import pytest

from yapper import offline
from yapper.config import config_from_dict
from yapper.transcriber import HallucinationFilter, ModelNotFoundError, clean_text, resolve_model_path


def test_offline_env():
    offline.apply_offline_env()
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"


def test_network_guard_blocks_external_but_allows_loopback():
    offline.install_network_guard()
    with pytest.raises(offline.NetworkBlockedError):
        socket.create_connection(("huggingface.co", 443), timeout=1)
    with pytest.raises(offline.NetworkBlockedError):
        socket.getaddrinfo("example.com", 80)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(offline.NetworkBlockedError):
        s.connect(("8.8.8.8", 53))
    s.close()
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    with pytest.raises(offline.NetworkBlockedError):
        u.sendto(b"x", ("1.1.1.1", 53))
    u.close()
    # ループバックは使える
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    c = socket.create_connection(srv.getsockname(), timeout=1)
    conn, _ = srv.accept()
    c.sendall(b"ok")
    assert conn.recv(2) == b"ok"
    for x in (c, conn, srv):
        x.close()
    assert socket.getaddrinfo("localhost", 80)


def test_huggingface_download_is_blocked():
    pytest.importorskip("huggingface_hub")
    offline.install_network_guard()
    from faster_whisper.utils import download_model

    with pytest.raises(Exception):
        download_model("tiny", local_files_only=False)


def test_hallucination_filter():
    f = HallucinationFilter(["ご視聴ありがとうございました", "Thank you for watching"])
    assert f.check("ご視聴ありがとうございました。") == "hallucination_phrase"
    assert f.check(" ご視聴 ありがとう ございました！") == "hallucination_phrase"
    assert f.check("THANK YOU FOR WATCHING!") == "hallucination_phrase"
    assert f.check("本日はご視聴ありがとうございました、次回もよろしく") is None
    assert f.check("。。") == "empty"


def test_clean_text_removes_spaces_between_japanese():
    assert clean_text(" 今日は いい 天気 ですね。 ", "ja") == "今日はいい天気ですね。"
    assert clean_text("Windows 11 を 使う", "ja") == "Windows 11 を使う"
    assert clean_text(" hello  world ", "en") == "hello world"


def test_resolve_model_path(tmp_path):
    cfg = config_from_dict({"asr": {"model": "large-v3-turbo", "model_dir": "models"}}, base_dir=tmp_path)
    with pytest.raises(ModelNotFoundError):
        resolve_model_path(cfg)
    d = tmp_path / "models" / "faster-whisper-large-v3-turbo"
    d.mkdir(parents=True)
    (d / "model.bin").write_bytes(b"x")
    assert resolve_model_path(cfg) == str(d)
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "model.bin").write_bytes(b"x")
    cfg2 = config_from_dict({"asr": {"model": str(other)}}, base_dir=tmp_path)
    assert resolve_model_path(cfg2) == str(other)


def test_silero_vad_streaming():
    pytest.importorskip("faster_whisper")
    pytest.importorskip("onnxruntime")
    from yapper.vad import SileroVAD

    vad = SileroVAD()
    probs = [vad(np.zeros(512, dtype=np.float32)) for _ in range(20)]
    assert max(probs) < 0.2
    vad.reset()
    rng = np.random.default_rng(0)
    p = vad((rng.standard_normal(512) * 0.01).astype(np.float32))
    assert 0.0 <= p <= 1.0
