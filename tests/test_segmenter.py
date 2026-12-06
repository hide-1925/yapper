import numpy as np

from yapper.config import FRAME_SAMPLES, VadConfig
from yapper.segmenter import FRAME_SEC, Segmenter

from conftest import ScriptedVAD


def frames(n):
    # フレーム番号を値に埋め込み、どのフレームが入ったか後で確かめられるようにする
    return [np.full(FRAME_SAMPLES, i, dtype=np.float32) for i in range(n)]


def ids(seg):
    return [int(v) for v in seg.audio[::FRAME_SAMPLES]]


def run(probs, cfg=None, flush=True):
    cfg = cfg or VadConfig(min_silence_ms=500, min_speech_ms=250, speech_pad_ms=200, max_segment_seconds=20)
    s = Segmenter(ScriptedVAD(probs), cfg)
    s.start(1)
    out = []
    emitted_at = []
    for i, f in enumerate(frames(len(probs))):
        segs = s.push(f)
        out += segs
        emitted_at += [i] * len(segs)
    if flush:
        out += s.flush()
        emitted_at += [len(probs)] * (len(out) - len(emitted_at))
    return s, out, emitted_at


def frames_for(seconds):
    return int(round(seconds / FRAME_SEC))


def test_two_utterances_are_emitted_as_soon_as_silence_is_confirmed():
    sp, si = frames_for(1.0), frames_for(1.0)
    probs = [0.0] * 10 + [0.9] * sp + [0.0] * si + [0.9] * sp + [0.0] * si
    s, segs, at = run(probs)
    assert len(segs) == 2
    assert [x.reason for x in segs] == ["silence", "silence"]
    # 1 つ目は無音が min_silence_ms 続いた時点（＝2 つ目の発話より前）で出る
    first_speech_end = 10 + sp
    assert at[0] == first_speech_end + s.min_silence_frames - 1
    assert at[0] < 10 + sp + si
    # 前後に pad が付く
    first = ids(segs[0])
    assert first[0] == 10 - s.pad_frames
    assert first[-1] == first_speech_end - 1 + s.pad_frames
    assert segs[0].index == 0 and segs[1].index == 1
    assert abs(segs[0].start_s - (10 - s.pad_frames) * FRAME_SEC) < 1e-9


def test_short_blip_is_discarded():
    probs = [0.0] * 5 + [0.9] * 3 + [0.0] * 40
    _, segs, _ = run(probs)
    assert segs == []


def test_release_flushes_ongoing_speech_and_trims_trailing_silence():
    probs = [0.0] * 3 + [0.9] * 30 + [0.0] * 5
    s, segs, _ = run(probs)
    assert len(segs) == 1 and segs[0].reason == "release"
    got = ids(segs[0])
    assert got[0] == 0  # 先頭 3 フレームのうち pad 分だけ（ここでは全部）含む
    assert got[-1] == 32 + min(5, s.pad_frames)


def test_brief_dip_does_not_split():
    probs = [0.9] * 30 + [0.0] * 8 + [0.9] * 30 + [0.0] * 30
    _, segs, _ = run(probs)
    assert len(segs) == 1  # 0.25 秒程度の間（息継ぎ）は区切らない


def test_long_speech_is_force_split_without_losing_frames():
    cfg = VadConfig(min_silence_ms=500, min_speech_ms=250, speech_pad_ms=200, max_segment_seconds=10)
    n = frames_for(35)
    probs = [0.9] * n
    for k in range(40, n, 50):  # ところどころ少し下がる（区切り候補）
        probs[k] = 0.3
    probs += [0.0] * 30
    s, segs, _ = run(probs, cfg)
    assert len(segs) >= 4
    assert all(seg.duration_s <= 10 + 1e-6 for seg in segs)
    assert [seg.reason for seg in segs[:-1]] == ["max_length"] * (len(segs) - 1)
    # 区切った文節をつなぐと、発話全体が欠けず重ならずに含まれる
    got = [i for seg in segs for i in ids(seg)]
    assert got == sorted(got) and len(set(got)) == len(got)
    assert set(range(0, frames_for(35))) <= set(got)


def test_session_restart_resets_state():
    probs = [0.9] * 20
    s = Segmenter(ScriptedVAD(probs + [0.0] * 40), VadConfig())
    s.start(1)
    for f in frames(20):
        s.push(f)
    assert s.in_speech
    s.start(2)
    assert not s.in_speech
    out = []
    for f in frames(40):
        out += s.push(f)
    assert out == []


def test_soft_max_uses_shorter_pause_for_long_segments():
    cfg = VadConfig(min_silence_ms=500, min_speech_ms=250, speech_pad_ms=200, max_segment_seconds=20,
                    soft_max_segment_seconds=8, soft_min_silence_ms=250)
    short_pause = [0.0] * frames_for(0.3)  # 0.3 秒の間（通常の 0.5 秒には足りない）
    probs = [0.9] * frames_for(4) + short_pause + [0.9] * frames_for(5) + short_pause + [0.9] * frames_for(3) + [0.0] * 30
    s, segs, _ = run(probs, cfg)
    # 4 秒時点の短い間では区切らず、9 秒を超えた後の短い間で区切る
    assert len(segs) == 2
    assert segs[0].reason == "silence"
    assert 9.0 < segs[0].duration_s < 10.0


def test_soft_max_disabled():
    cfg = VadConfig(min_silence_ms=500, min_speech_ms=250, speech_pad_ms=200, max_segment_seconds=20,
                    soft_max_segment_seconds=0)
    short_pause = [0.0] * frames_for(0.3)
    probs = [0.9] * frames_for(9) + short_pause + [0.9] * frames_for(3) + [0.0] * 30
    _, segs, _ = run(probs, cfg)
    assert len(segs) == 1
