"""Generate the quiet dictation cue sounds into assets/sounds/ (numpy only)."""
import wave
from pathlib import Path

import numpy as np

SR = 44100
OUT = Path(__file__).resolve().parent.parent / "assets" / "sounds"


def tone(notes, peak_dbfs):
    """notes: [(freq_hz, dur_s)] played back-to-back; soft sine with Hann-ish envelope."""
    parts = []
    for f, d in notes:
        t = np.arange(int(SR * d)) / SR
        env = np.sin(np.pi * t / d) ** 2  # smooth in/out, no clicks
        parts.append(np.sin(2 * np.pi * f * t) * env)
    x = np.concatenate(parts)
    x = x / np.max(np.abs(x)) * (10 ** (peak_dbfs / 20))
    return (x * 32767).astype("<i2")


def save(name, data):
    OUT.mkdir(parents=True, exist_ok=True)
    with wave.open(str(OUT / name), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(data.tobytes())


if __name__ == "__main__":
    save("start.wav", tone([(659.25, 0.055), (880.0, 0.065)], -26))   # E5 -> A5, up, 120 ms
    save("stop.wav", tone([(880.0, 0.055), (659.25, 0.065)], -26))    # A5 -> E5, down, 120 ms
    # meeting cues: own, lower pitch, three soft notes, quieter than dictation (-33 dBFS)
    save("meeting_start.wav", tone([(392.0, 0.05), (493.88, 0.05), (587.33, 0.07)], -33))  # G4 B4 D5 up
    save("meeting_stop.wav", tone([(587.33, 0.05), (493.88, 0.05), (392.0, 0.07)], -33))   # D5 B4 G4 down
    save("cancel.wav", tone([(523.25, 0.09)], -32))                   # C5, 90 ms, softer
