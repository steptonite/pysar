"""Whisper mode (default off) and meeting start/stop cues."""
import wave

import numpy as np

from pysar import sounds
from pysar.recorder import (
    CHUNK_SIZE, PAUSE_SEC, MIN_SEG_SEC, MAX_SEG_SEC, SAMPLE_RATE, SILENCE_MARGIN,
    WHISPER_ABS_MIN, pcm_to_wav, whisper_boost,
)
from pysar.recordings import DEFAULTS
from pysar.segmenter import Segmenter


def _speechlike(db, dur=3.0, seed=0):
    rng = np.random.default_rng(seed)
    n = int(dur * SAMPLE_RATE)
    t = np.arange(n) / SAMPLE_RATE
    env = np.clip(np.sin(2 * np.pi * 4 * t), 0, None) ** 0.5
    x = env * rng.standard_normal(n)
    x = x / np.sqrt(np.mean(x[env > 0] ** 2)) * 10 ** (db / 20)
    return x.astype(np.float32)


def _segments(x, abs_min=None):
    s = Segmenter(SAMPLE_RATE, CHUNK_SIZE, PAUSE_SEC, MIN_SEG_SEC, MAX_SEG_SEC,
                  SILENCE_MARGIN, abs_min=abs_min)
    n = len(x) // CHUNK_SIZE
    out = [s.feed(x[i * CHUNK_SIZE:(i + 1) * CHUNK_SIZE]) for i in range(n)]
    out.append(s.flush())
    return [o for o in out if o is not None]


def test_defaults():
    assert DEFAULTS["whisper_mode"] is False
    assert DEFAULTS["sound_cues_meeting"] is True


def test_segmenter_default_unchanged_and_whisper_floor_catches_quiet():
    quiet = _speechlike(-54)  # RMS below the default 0.003 floor, above 0.0015
    assert _segments(quiet) == []
    assert len(_segments(quiet, abs_min=WHISPER_ABS_MIN)) >= 1


def test_whisper_mode_silence_still_silent():
    z = np.zeros(SAMPLE_RATE * 3, dtype=np.float32) + 1e-5
    assert _segments(z, abs_min=WHISPER_ABS_MIN) == []


def test_whisper_boost_level_and_cap():
    x = _speechlike(-40)
    y = whisper_boost(x)
    rms = float(np.sqrt(np.mean(y.astype(np.float64) ** 2)))
    assert 20 * np.log10(rms) > -30 and np.abs(y).max() <= 0.951
    noise = (np.random.default_rng(1).standard_normal(16000) * 10 ** (-70 / 20)).astype(np.float32)
    gain = float(np.sqrt(np.mean(whisper_boost(noise) ** 2)) / np.sqrt(np.mean(noise ** 2)))
    assert gain <= 16.5  # noise bed is not blown up beyond +24 dB


def test_pcm_to_wav_default_path_identical_without_flag():
    x = _speechlike(-30)
    assert pcm_to_wav(x.tobytes()) == pcm_to_wav(x.tobytes(), whisper=False)
    assert pcm_to_wav(x.tobytes(), whisper=True) != pcm_to_wav(x.tobytes())


def _load(kind):
    with wave.open(str(sounds._DIR / f"{kind}.wav"), "rb") as w:
        d = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
        return d, w.getframerate()


def test_meeting_cues_exist_quieter_than_dictation():
    s, _ = _load("start")
    for kind in ("meeting_start", "meeting_stop"):
        d, sr = _load(kind)
        assert 120 <= len(d) / sr * 1000 <= 220
        assert np.abs(d).max() < np.abs(s).max()
        assert abs(d[0]) < 0.01 and abs(d[-1]) < 0.01
        assert sounds.duration(kind) > 0
