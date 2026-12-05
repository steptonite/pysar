"""Quiet start / stop / cancel cues for dictation. Never blocks, never raises.

NSSound.play() is asynchronous; if AppKit is missing we fall back to `afplay`
in a detached process. Volume: "quiet" or "normal" (the files themselves are
already ~-26 dBFS peak)."""
from __future__ import annotations

import subprocess
import wave
from pathlib import Path

_DIR = Path(__file__).resolve().parent.parent / "assets" / "sounds"
_VOL = {"quiet": 0.45, "normal": 1.0}
VOLUMES = tuple(_VOL)
_cache: dict = {}


def duration(kind: str) -> float:
    """Length of the cue in seconds (0.0 if the file is missing)."""
    try:
        with wave.open(str(_DIR / f"{kind}.wav"), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return 0.0


def play(kind: str, volume: str = "normal") -> None:
    path = _DIR / f"{kind}.wav"
    if not path.exists():
        return
    vol = _VOL.get(volume, 1.0)
    try:
        from AppKit import NSSound

        snd = NSSound.alloc().initWithContentsOfFile_byReference_(str(path), True)
        if snd is None:
            raise RuntimeError("NSSound load failed")
        snd.setVolume_(vol)
        _cache["last"] = snd  # keep a reference until playback ends
        snd.play()
    except Exception:
        try:
            subprocess.Popen(
                ["afplay", "-v", str(vol), str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
