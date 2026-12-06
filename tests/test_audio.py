import numpy as np
import pytest

from yapper.audio import FrameAssembler, StreamingResampler, load_audio_file


def _peak_freq(x, rate):
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    return np.fft.rfftfreq(len(x), 1 / rate)[np.argmax(spec)]


@pytest.mark.parametrize("src", [48000, 44100, 32000, 22050, 8000])
def test_resampler_preserves_tone_and_length(src):
    secs = 2.0
    t = np.arange(int(src * secs)) / src
    x = np.sin(2 * np.pi * 1000 * t).astype(np.float32)
    r = StreamingResampler(src, 16000)
    # ばらばらのブロック長で流しても連続であること
    out = []
    i = 0
    for n in [100, 2000, 1, 4800, 333] * 1000:
        if i >= len(x):
            break
        out.append(r.process(x[i:i + n]))
        i += n
    y = np.concatenate(out)
    assert abs(len(y) - secs * 16000) <= 40
    assert abs(_peak_freq(y[2000:-2000], 16000) - 1000) < 10
    # 一括処理と同じ結果
    y1 = StreamingResampler(src, 16000).process(x)
    assert len(y1) == len(y)
    assert np.allclose(y1, y, atol=1e-4)


def test_resampler_antialiasing():
    src = 48000
    t = np.arange(src) / src
    x = np.sin(2 * np.pi * 12000 * t)  # 16kHz に落とすと 4kHz に折り返す成分
    y = StreamingResampler(src, 16000).process(x)
    assert np.sqrt(np.mean(y[500:-500] ** 2)) < 0.02


def test_passthrough():
    x = np.random.default_rng(0).standard_normal(1000).astype(np.float32)
    assert np.array_equal(StreamingResampler(16000, 16000).process(x), x)


def test_frame_assembler():
    fa = FrameAssembler(512)
    frames = fa.push(np.ones(700, dtype=np.float32)) + fa.push(np.ones(400, dtype=np.float32))
    assert len(frames) == 2 and all(len(f) == 512 for f in frames)
    tail = fa.flush()
    assert len(tail) == 1 and tail[0][:76].sum() == 76 and tail[0][76:].sum() == 0
    assert fa.flush() == []


def test_load_wav(tmp_path):
    import wave

    rate = 48000
    x = (0.5 * np.sin(2 * np.pi * 440 * np.arange(rate) / rate) * 32767).astype("<i2")
    p = tmp_path / "a.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.repeat(x, 2).tobytes())
    y = load_audio_file(str(p))
    assert abs(len(y) - 16000) <= 2
    assert abs(_peak_freq(y, 16000) - 440) < 5
