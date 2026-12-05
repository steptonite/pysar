"""Чи можна тримати VPIO (ехо ріже Apple до віспера) і НЕ глушити дзвінок.

13.09.2026. call_audio_selftest.py: з VPIO звук дзвінка −23.8 дБ, мік −9.4 дБ,
хоча _duck_min стоїть. Перебираємо, як і коли ставити приглушення, і міряємо
тим самим приладом (тон у динаміках + мова, мікрофон читає сторонній процес).
Аудіо не пишеться, лише числа.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import AVFAudio  # noqa: E402
import AVFoundation  # noqa: E402

SELFTEST = ROOT / "tools" / "call_audio_selftest.py"
PHASE = 12
SETTLE = 5


def duck_cfg(advanced: bool):
    return AVFAudio.AVAudioVoiceProcessingOtherAudioDuckingConfiguration(
        advanced, AVFAudio.AVAudioVoiceProcessingOtherAudioDuckingLevelMin
    )


def start_vpio(cfg: str):
    eng = AVFoundation.AVAudioEngine.alloc().init()
    inp = eng.inputNode()
    ok, err = inp.setVoiceProcessingEnabled_error_(True, None)
    if not ok:
        return None, f"VPIO не ввімкнувся: {err}"
    note = []
    if cfg in ("min", "adv"):
        inp.setVoiceProcessingOtherAudioDuckingConfiguration_(duck_cfg(cfg == "adv"))
    fmt = None
    for _ in range(20):
        fmt = inp.inputFormatForBus_(0)
        if fmt.sampleRate() > 0:
            break
        time.sleep(0.15)
    inp.installTapOnBus_bufferSize_format_block_(0, 4096, fmt, lambda b, w: None)
    ok, err = eng.startAndReturnError_(None)
    if not ok:
        return None, f"старт: {err}"
    if cfg == "after":
        inp.setVoiceProcessingOtherAudioDuckingConfiguration_(duck_cfg(False))
    if cfg == "outmute":
        with contextlib.suppress(Exception):
            eng.outputNode().setVoiceProcessingEnabled_error_(False, None)
    with contextlib.suppress(Exception):
        c = inp.voiceProcessingOtherAudioDuckingConfiguration()
        note.append(f"прочитано: advanced={c.enableAdvancedDucking} level={c.duckingLevel}")
    return (eng, inp), "; ".join(note)


def stop_vpio(h) -> None:
    if not h:
        return
    eng, inp = h
    with contextlib.suppress(Exception):
        inp.removeTapOnBus_(0)
    eng.stop()
    with contextlib.suppress(Exception):
        inp.setVoiceProcessingEnabled_error_(False, None)


def main() -> None:
    work = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/vpio_duck")
    work.mkdir(parents=True, exist_ok=True)
    steps = [
        ("A", "нічого", None),
        ("B", "VPIO без налаштування", "none"),
        ("C", "VPIO + Min до старту (як було)", "min"),
        ("D", "VPIO + advanced Min", "adv"),
        ("E", "VPIO + Min ПІСЛЯ старту", "after"),
        ("F", "нічого після", None),
    ]
    sr, total = 44100, PHASE * len(steps) + 15
    t = np.arange(sr * total) / sr
    tone = work / "tone.wav"
    with wave.open(str(tone), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((0.05 * np.sin(2 * np.pi * 6000 * t) * 32767).astype(np.int16).tobytes())
    speech = work / "speech.aiff"
    subprocess.run(["say", "-o", str(speech), "Перевіряємо звук дзвінка. " * 80], check=True)

    rows: list[dict] = []
    m = subprocess.Popen([sys.executable, str(SELFTEST), "--meter"], stdout=subprocess.PIPE, text=True)
    threading.Thread(target=lambda: [rows.append(json.loads(x)) for x in m.stdout], daemon=True).start()
    time.sleep(2)
    players = [subprocess.Popen(["afplay", str(tone)]), subprocess.Popen(["afplay", str(speech)])]
    time.sleep(2)
    res = []
    for key, title, cfg in steps:
        h, note = (None, "")
        if cfg:
            try:
                h, note = start_vpio(cfg)
            except Exception as e:
                note = f"виняток: {e}"
        t0 = time.time()
        time.sleep(PHASE)
        win = [r for r in rows if t0 + SETTLE <= r["t"] <= t0 + PHASE]
        stop_vpio(h)
        db = lambda k: 20 * np.log10(np.median([r[k] for r in win]) + 1e-9)  # noqa: E731
        res.append((key, title, db("tone"), db("speech"), note))
        time.sleep(3)
    for p in players:
        p.kill()
    m.kill()
    bt, bs = res[0][2], res[0][3]
    for key, title, tn, sp, note in res:
        print(f"{key} {title:34} динаміки {tn - bt:+6.1f} дБ · мік {(sp - bs) - (tn - bt):+6.1f} дБ  {note}")


if __name__ == "__main__":
    main()
