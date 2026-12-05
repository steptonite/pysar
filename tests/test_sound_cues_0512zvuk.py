"""Dictation cue sounds: files, settings defaults, head-mute, segmenter safety."""
import threading
import wave

import numpy as np

from pysar import sounds
from pysar.recorder import (
    CHUNK_SIZE, PAUSE_SEC, MIN_SEG_SEC, MAX_SEG_SEC, SAMPLE_RATE, SILENCE_MARGIN,
    AudioRecorder,
)
from pysar.recordings import DEFAULTS
from pysar.segmenter import Segmenter


def _load(kind):
    with wave.open(str(sounds._DIR / f"{kind}.wav"), "rb") as w:
        sr = w.getframerate()
        d = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
    return d, sr


def test_cue_files_short_and_quiet():
    for kind, lo, hi in (("start", 80, 150), ("stop", 80, 150), ("cancel", 60, 150)):
        d, sr = _load(kind)
        ms = len(d) / sr * 1000
        peak = 20 * np.log10(np.abs(d).max())
        assert lo <= ms <= hi, (kind, ms)
        assert -32.5 <= peak <= -24.5, (kind, peak)
        assert abs(d[0]) < 0.01 and abs(d[-1]) < 0.01  # no clicks
    assert sounds.duration("start") > 0


def test_defaults_on_and_normal_volume():
    assert DEFAULTS["sound_cues"] is True
    assert DEFAULTS["sound_cues_volume"] in sounds.VOLUMES


def test_play_never_raises_on_unknown_kind():
    sounds.play("nope")


def _stream_blocks(rec_sr_blocks):
    seg = Segmenter(SAMPLE_RATE, CHUNK_SIZE, PAUSE_SEC, MIN_SEG_SEC, MAX_SEG_SEC, SILENCE_MARGIN)
    out = []
    for b in rec_sr_blocks:
        r = seg.feed(b)
        if r is not None:
            out.append(r)
    f = seg.flush()
    if f:
        out.append(f)
    return out


def _resampled_cue():
    d, sr = _load("start")
    n = int(len(d) * SAMPLE_RATE / sr)
    return np.interp(np.linspace(0, len(d) - 1, n), np.arange(len(d)), d).astype(np.float32)


def _blocks(x):
    pad = (-len(x)) % CHUNK_SIZE
    x = np.concatenate([x, np.zeros(pad, np.float32)])
    return [x[i:i + CHUNK_SIZE] for i in range(0, len(x), CHUNK_SIZE)]


def test_muted_cue_gives_no_segment():
    rng = np.random.default_rng(1)
    noise = (rng.standard_normal(SAMPLE_RATE) * 1e-4).astype(np.float32)
    muted = np.zeros_like(_resampled_cue())  # what the recorder emits for the head
    assert _stream_blocks(_blocks(np.concatenate([muted, noise, noise]))) == []


def test_recorder_blanks_head(monkeypatch):
    rate = SAMPLE_RATE

    class FakeStream:
        def __init__(self):
            self.n = 0
        def read(self, size):
            self.n += 1
            if self.n > 6:
                rec._stop_event.set()
            return np.full((size, 1), 0.2, dtype=np.float32), False
        def stop(self): pass
        def close(self): pass

    rec = AudioRecorder()
    rec._rate = rate
    monkeypatch.setattr(rec, "_open_stream", lambda: FakeStream())
    rec.head_mute_sec = 3600.0  # whole fake take lies inside the muted head
    rec._stop_event.clear()
    rec._frames = []
    rec._raw_frames = []
    rec._segmenter = None
    rec._on_segment = None
    rec._on_error = None
    t = threading.Thread(target=rec._record)
    t.start(); t.join(5)
    pcm = np.frombuffer(b"".join(rec._frames), np.float32)
    assert pcm.size > 0 and float(np.abs(pcm).max()) == 0.0
