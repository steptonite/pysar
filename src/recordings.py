"""Optional on-disk recording archive + persisted settings.

By default Pysar keeps audio only in memory (private). When the user
turns on "Save recordings" in the menu bar, each dictation's WAV is written
here *before* transcription — so a failed/aborted run can be recovered
(re-transcribed without re-speaking). Only the newest N files are kept; older
ones are deleted automatically, so disk use stays bounded.
"""

import contextlib
import json
import re
from datetime import datetime
from pathlib import Path

from .config import (
    DEFAULT_HOTKEY,
    DEFAULT_LANG_HOTKEYS,
    DEFAULT_MODE,
    LANG_HOTKEY_ACTIONS,
    MAX_PROFILE_SETS,
)
from .i18n import UI_LANGS
from .paths import data_dir
from .profiles import DEFAULT_PROFILES, LEGACY_SURZHYK_STYLES

_BASE = data_dir()
_SETTINGS = _BASE / "settings.json"
_RECORDINGS = _BASE / "recordings"
# TTS voice-dataset archive. Deliberately NOT the recordings folder: recordings
# are a rolling recovery buffer (pruned to keep_last, normalized, 16 kHz), the
# dataset is a corpus that only grows (full-band, untouched level, paired with
# the transcript). Mixing them would either prune away training data or fill the
# disk with recovery copies.
_DATASET = _BASE / "dataset"
# Meeting/call recovery buffers. Rotated on their OWN setting (meeting_keep_last),
# never on keep_last: a meeting is far heavier than a dictation and far more
# valuable, so ordinary chatter must not be able to push the one recording that
# mattered out of the window. "Keep everything" is one of the offered options.
_MEETINGS = _BASE / "meetings"
_DATASET_INDEX = "metadata.jsonl"

DEFAULTS = {
    "save_recordings": False,
    "keep_last": 10,
    # Last-used language survives a restart (was reset to DEFAULT_MODE every launch).
    "mode": DEFAULT_MODE,
    # Input device *name* (stable across reconnect; index isn't). None = system default.
    "mic": None,
    # Reflects the macOS login-item registration; the real source of truth is
    # SMAppService, this is just so the menu checkmark survives a restart.
    "launch_at_login": False,
    # Speech profiles (whisper prompt priming — see profiles.py). `profiles` is
    # None until first load, then seeded with the shipped defaults so the user
    # can edit/import freely afterward. `active_profiles` maps a language code to
    # the profile names toggled on FOR THAT LANGUAGE — each language carries its
    # own group, and switching mode swaps which group composes into the prompt.
    "profiles": None,
    "active_profiles": {"uk": ["Суржик / розмова"]},
    # Hotkeys, freely user-assignable (captured live in Settings). Each binding is
    # {"keycode", "mods"}; the toggle defaults to Caps Lock, the language switches
    # to ⌃⌥U/R/E. Normalised on load (legacy "hotkey_keycode" int is migrated).
    "hotkey": DEFAULT_HOTKEY,
    "lang_hotkeys": DEFAULT_LANG_HOTKEYS,
    # Settings-window appearance: "auto" follows macOS, else forced light/dark.
    "ui_theme": "auto",
    # App language — currently drives only the copied AI prompt's language.
    "ui_lang": "uk",
    # Dictation mode: "batch" transcribes the whole clip once at the end (default,
    # highest quality); "streaming" cuts on pauses and types each sentence live.
    "dictation_mode": "batch",
    # Quiet cue sounds at dictation start / end / cancel; volume "quiet"|"normal".
    "sound_cues": True,
    "sound_cues_volume": "normal",
    # Same cues around a meeting capture (own, quieter sounds); played outside the capture window.
    "sound_cues_meeting": True,
    # Whisper mode for dictation: lower segmenter floor + stronger boost. Off by default.
    "whisper_mode": False,
    # Profile sets: named bundles of profile names, each activated all-at-once by
    # ⌃⌥<digit> (digit = 1-based index). Empty until the user creates one.
    "profile_sets": [],
    # "Transcribe everything" (meeting/call) mode — system audio + mic → live
    # transcript window. Configurable from its own Settings screen:
    #   meeting_capture_mic — also capture the mic, not just system audio
    #   meeting_save_file   — write the transcript to ~/…/Pysar/transcripts
    #   meeting_on_top      — float the transcript window above other windows
    #   meeting_mode        — transcription language; None = inherit the dictation
    #                         mode live (so the picker can stay out of the way)
    #   meeting_prompt      — custom names/jargon to bias decoding (our edge; empty
    #                         falls back to the active speech profiles, as before)
    "meeting_capture_mic": True,
    #   meeting_mic_aec — мікрофон через Voice Processing IO Apple: апаратний AEC
    #                     ріже ехо власних динаміків ДО віспера (заміряно −22 dB
    #                     12.09.2026), тому зустріч можна писати без навушників.
    #                     🔴 Ціна: VPIO бере СИСТЕМНИЙ мікрофон за замовчуванням —
    #                     мік, вибраний у меню, цей шлях не закріплює.
    #                     🔴 13.09.2026 ВИМКНЕНО: поки Писар пише зустріч, VPIO
    #                     глушить мік для Telegram/Zoom і приглушує чужий звук.
    "meeting_mic_aec": False,
    "meeting_save_file": True,
    "meeting_on_top": False,
    "meeting_mode": None,
    "meeting_prompt": "",
    #   meeting_prompt_source — "custom" = use the field above; "profiles" = use
    #                           the active dictation profiles of the meeting language
    "meeting_prompt_source": "custom",
    #   saved_prompts — named custom-hint presets shared by the meeting and
    #                   file-transcription screens ([{name, text}]); the plain
    #                   meeting_prompt/ft_prompt fields kept losing hand-crafted
    #                   hints on every overwrite
    "saved_prompts": [],
    #   meeting_source_mode — speaker separation in the transcript:
    #     "off"   = mixed stream, no source labels (as before)
    #     "fast"  = one mixed pass; label each segment by the louder source (RMS)
    #     "smart" = two separate whisper passes (system / mic) → reliable labels,
    #               ~2× slower when both speak (one shared model, RAM unchanged)
    "meeting_source_mode": "off",
    #   meeting_diarize — після Стоп пройтись по запису й розділити спікерів
    #                     УСЕРЕДИНІ каналу (кілька людей в одній доріжці).
    #                     🔴 12.09.2026. Було вимкнено — і в чужій установці
    #                     (Катя) це означало просто «спікерів немає»: людина не
    #                     знала, що є режим, а моделі не качались, бо їх тягне
    #                     саме вмикач. Тепер увімкнено з коробки, а ~110 МБ
    #                     моделей приїжджають фоном на старті (_prefetch_diar).
    "meeting_diarize": True,
    #   diar_mic — шукати голоси і в доріжці мікрофона. За замовчуванням ні:
    #             мікрофон — це власник мака, і кластеризація там знаходить
    #             дихання та уривки, а не людей. Вмикати, коли в мікрофон
    #             справді говорили двоє — одна кімната, один ноут.
    "diar_mic": False,
    #   diar_on_migrated — службовий прапорець разового переходу на «увімкнено».
    #                     Оновлення не має тихо лишати стару установку без
    #                     розділення лише тому, що ключ у файлі вже лежав як
    #                     false. Прапорець ставиться один раз; далі рішення
    #                     людини (вимкнула — значить вимкнено) поважається.
    "diar_on_migrated": False,
    #   aec_off_migrated — разове вимкнення meeting_mic_aec у вже наявних установках.
    "aec_off_migrated": False,
    #   meeting_island_frame — last position/size of the floating transcript island
    #                          ({x,y,w,h}); None = default (top-right of the screen)
    "meeting_island_frame": None,
    #   meeting_hidden — record to file only, never show the floating island
    "meeting_hidden": False,
    #   meeting_island_opacity — floating island translucency (liquid-glass), 0.0–1.0
    "meeting_island_opacity": 0.92,
    # Enhance — post-dictation LLM styling via Ollama (see postprocessor.py):
    #   enhance_enabled — run the transform on every batch dictation
    #   enhance_model   — Ollama model tag doing the rewrite
    #   enhance_style   — a profiles.STYLE_PRESETS key, or "custom" = the
    #                     style_prompt of the active speech profiles only
    "enhance_enabled": False,
    "enhance_model": "gemma3:4b",
    "enhance_style": "custom",
    # Voice-dataset capture: every dictation is also archived full-band with its
    # transcript, building a paired corpus for training a personal TTS voice.
    # Independent of save_recordings — that one is a recovery buffer, this is a
    # corpus that never prunes.
    "tts_dataset": False,
    #   meeting_keep_last — how many meeting/call recordings to keep on disk
    #                       (0 = keep everything). Separate from keep_last: the
    #                       default is deliberately generous because one call
    #                       cannot be re-recorded, and 500 MB of chatter must not
    #                       evict it.
    "meeting_keep_last": 50,
    #   ft_diarize — те саме розділення спікерів для транскрибації файлів
    "ft_diarize": False,
    #   diar_speakers — скільки голосів людина ПАМʼЯТАЄ (0 = хай рушій рахує сам)
    "diar_speakers": 0,
    #   thermal_mode — коли ставити важку роботу на паузу через нагрів:
    #   off / gentle (88°) / normal (95°) / hot (101°). Дефолт «Звичайно»:
    #   мак, який пече сам себе годину, — гірший сценарій, ніж робота,
    #   що триває довше.
    "thermal_mode": "normal",
    #   thermal_meeting / thermal_ft — окремі вмикачі сторожа на двох ділянках:
    #   розділення голосів після «Стоп» і черга транскрибації файлів. Поріг у
    #   них спільний (thermal_mode), а от чи стерегти — рішення різне: зустріч
    #   людина чекає зараз, а черга файлів може й потерпіти.
    "thermal_meeting": True,
    "thermal_ft": True,
}
UI_THEMES = ("auto", "light", "dark")
KEEP_LAST_OPTIONS = (5, 10, 20, 50, 100, 500)
# Meeting rotation offers the same counts plus an explicit "never delete" — the
# whole reason the recovery buffer exists is the one-off phone call, and a user
# who fears losing it must be able to switch rotation off entirely.
MEETING_KEEP_ALL = 0
MEETING_KEEP_OPTIONS = (*KEEP_LAST_OPTIONS, MEETING_KEEP_ALL)
# One meeting on disk = "<stem>-mic.wav" + "<stem>-sys.wav", where <stem> is the
# capture's start timestamp; a recover-restart mid-meeting adds "-2", "-3" pairs.
# The timestamp is what identifies the SESSION, so rotation can drop a whole
# conversation at once instead of half of one.
_MEETING_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})(?:-\d+)?-(?:mic|sys)\.wav$")


def recordings_dir() -> Path:
    _RECORDINGS.mkdir(parents=True, exist_ok=True)
    return _RECORDINGS


def dataset_dir() -> Path:
    _DATASET.mkdir(parents=True, exist_ok=True)
    return _DATASET


def meetings_dir() -> Path:
    _MEETINGS.mkdir(parents=True, exist_ok=True)
    return _MEETINGS


def dataset_stats() -> tuple[int, float]:
    """(clip count, total hours) of the collected corpus — what the Settings
    screen shows so the progress toward a trainable dataset is visible."""
    try:
        import wave

        clips = list(_DATASET.glob("*.wav"))
        secs = 0.0
        for p in clips:
            with contextlib.suppress(Exception), wave.open(str(p), "rb") as wf:
                secs += wf.getnframes() / float(wf.getframerate() or 1)
        return len(clips), secs / 3600.0
    except Exception:
        return 0, 0.0


def save_dataset_clip(wav_bytes: bytes, text: str, lang: str = "", rate: int = 0) -> Path | None:
    """Archive one dictation as a TTS training pair: the WAV plus its transcript.

    Audio alone is not a dataset — a voice model is trained on (audio, text)
    pairs, and Pysar already produces both, which is the whole reason to collect
    here rather than re-recording read prompts later. The transcript must be the
    RAW whisper output (what was actually said), never the LLM-enhanced rewrite.

    A clip with no text is skipped: it would be dead weight in the corpus.
    """
    if not wav_bytes or not (text or "").strip():
        return None
    try:
        d = dataset_dir()
        base = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        path = d / f"{base}.wav"
        i = 1
        while path.exists():
            path = d / f"{base}_{i}.wav"
            i += 1
        path.write_bytes(wav_bytes)
        # One JSON object per line, appended — a corpus index that survives a
        # crash mid-write and is trivially converted to whatever a trainer wants.
        entry = {
            "file": path.name,
            "text": text.strip(),
            "lang": lang,
            "rate": rate,
            "ts": datetime.now().isoformat(timespec="seconds"),
        }
        with (d / _DATASET_INDEX).open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return path
    except Exception as e:
        print(f"⚠️ could not save dataset clip: {e}")
        return None


_VALID_MODS = ("control", "option", "command", "shift")


def _norm_binding(b) -> dict | None:
    """Coerce a stored binding into {"keycode": int, "mods": [valid mods]} or None."""
    if isinstance(b, dict) and isinstance(b.get("keycode"), int):
        mods = [m for m in (b.get("mods") or []) if m in _VALID_MODS]
        return {"keycode": b["keycode"], "mods": mods}
    return None


def _norm_hotkey(hk, legacy_keycode) -> dict:
    """The toggle binding, migrating the pre-combo `hotkey_keycode` int if needed."""
    b = _norm_binding(hk)
    if b:
        return b
    if isinstance(legacy_keycode, int):
        return {"keycode": legacy_keycode, "mods": []}
    return {"keycode": DEFAULT_HOTKEY["keycode"], "mods": list(DEFAULT_HOTKEY["mods"])}


def _norm_lang_hotkeys(lst) -> list[dict]:
    """One binding per language slot, in LANG_HOTKEY_ACTIONS order; any missing or
    invalid slot falls back to its default."""
    stored = {}
    if isinstance(lst, list):
        for h in lst:
            if not isinstance(h, dict) or h.get("action") not in LANG_HOTKEY_ACTIONS:
                continue
            if h.get("keycode") is None:  # explicitly unassigned (user cleared it)
                stored[h["action"]] = {"action": h["action"], "keycode": None, "mods": []}
                continue
            b = _norm_binding(h)
            if b:
                stored[h["action"]] = {"action": h["action"], **b}
    defaults = {h["action"]: h for h in DEFAULT_LANG_HOTKEYS}
    out = []
    for action in LANG_HOTKEY_ACTIONS:
        if action in stored:
            out.append(stored[action])
        else:
            d = defaults[action]
            out.append({"action": action, "keycode": d["keycode"], "mods": list(d["mods"])})
    return out


def _norm_profile_sets(lst) -> list[dict]:
    """Structural clean of stored profile sets: keep up to MAX_PROFILE_SETS, each
    a {"name": str, "members": [str], "keycode": int|None, "mods": [str]}. A
    keycode of None means "use the default ⌃⌥<digit> for this index"; an explicit
    binding overrides it. Bad entries are dropped; member existence isn't checked
    here (profiles may load later), the activator skips strays."""
    out: list[dict] = []
    if isinstance(lst, list):
        for s in lst:
            if not isinstance(s, dict):
                continue
            name = str(s.get("name", "")).strip()
            if not name:
                continue
            members = [str(m) for m in (s.get("members") or []) if isinstance(m, str)]
            b = _norm_binding(s)  # an explicit override binding, or None → default
            out.append(
                {
                    "name": name,
                    "members": members,
                    "keycode": b["keycode"] if b else None,
                    "mods": b["mods"] if b else [],
                }
            )
            if len(out) >= MAX_PROFILE_SETS:
                break
    return out


def load_settings() -> dict:
    merged = dict(DEFAULTS)
    data: dict = {}
    try:
        data = json.loads(_SETTINGS.read_text())
        for k in DEFAULTS:
            if k in data:
                merged[k] = data[k]
        if merged["keep_last"] not in KEEP_LAST_OPTIONS:
            merged["keep_last"] = DEFAULTS["keep_last"]
        if merged["meeting_keep_last"] not in MEETING_KEEP_OPTIONS:
            merged["meeting_keep_last"] = DEFAULTS["meeting_keep_last"]
        if merged["ui_theme"] not in UI_THEMES:
            merged["ui_theme"] = DEFAULTS["ui_theme"]
        if merged["ui_lang"] not in UI_LANGS:
            merged["ui_lang"] = DEFAULTS["ui_lang"]
        if merged["sound_cues_volume"] not in ("quiet", "normal"):
            merged["sound_cues_volume"] = DEFAULTS["sound_cues_volume"]
        merged["sound_cues"] = bool(merged["sound_cues"])
        merged["sound_cues_meeting"] = bool(merged["sound_cues_meeting"])
        merged["whisper_mode"] = bool(merged["whisper_mode"])
        if merged["dictation_mode"] not in ("batch", "streaming"):
            merged["dictation_mode"] = DEFAULTS["dictation_mode"]
        # 🔴 12.09.2026. Разовий перехід: розділення спікерів стало дефолтом, і
        # вже наявні установки теж мають його отримати — інакше «оновив, а нічого
        # не змінилось». Далі прапорець стоїть, і вимкнення руками не відкотиться.
        if not merged.get("diar_on_migrated"):
            merged["meeting_diarize"] = True
            merged["diar_on_migrated"] = True
        # 🔴 13.09.2026. VPIO забирав системний мік у режим обробки голосу: у
        # Telegram/Zoom людину переставало бути чути, а чужий звук ставав тихим
        # (у автора й у Каті). Тож AEC вимкнено і в тих, у кого в файлі вже лежить true.
        if not merged.get("aec_off_migrated"):
            merged["meeting_mic_aec"] = False
            merged["aec_off_migrated"] = True
    except Exception:
        pass  # missing/invalid settings file → fall back to defaults
    # Normalise hotkeys into fresh dicts (also migrates the legacy int keycode).
    merged["hotkey"] = _norm_hotkey(merged.get("hotkey"), data.get("hotkey_keycode"))
    merged["lang_hotkeys"] = _norm_lang_hotkeys(merged.get("lang_hotkeys"))
    # Seed profiles on first run (None = never persisted), and always hand back
    # fresh mutable copies so a caller can't accidentally mutate DEFAULTS.
    if merged["profiles"] is None:
        merged["profiles"] = [dict(p) for p in DEFAULT_PROFILES]
    else:
        merged["profiles"] = [dict(p) for p in merged["profiles"]]
        # Migration: superseded shipped surzhyk styles are upgraded to the
        # current default. Only exact legacy strings are replaced;
        # user-customized styles stay untouched.
        new_style = next(
            (
                p.get("style_prompt")
                for p in DEFAULT_PROFILES
                if p.get("name") == "Суржик / розмова"
            ),
            None,
        )
        for p in merged["profiles"]:
            if new_style and p.get("style_prompt") in LEGACY_SURZHYK_STYLES:
                p["style_prompt"] = new_style
    # active_profiles: migrate the old flat list (pre-per-language) into the uk
    # group, then hand back a fresh dict of fresh lists.
    act = merged["active_profiles"]
    if isinstance(act, list):
        act = {"uk": act}
    merged["active_profiles"] = {lng: list(names) for lng, names in act.items()}
    merged["profile_sets"] = _norm_profile_sets(merged.get("profile_sets"))
    return merged


def save_settings(settings: dict) -> None:
    try:
        _BASE.mkdir(parents=True, exist_ok=True)
        payload = {k: settings.get(k, DEFAULTS[k]) for k in DEFAULTS}
        _SETTINGS.write_text(json.dumps(payload, indent=2))
    except Exception as e:
        print(f"⚠️ could not save settings: {e}")


def save_recording(wav_bytes: bytes, keep_last: int) -> Path | None:
    """Write the WAV with a timestamped name, then prune to the newest keep_last."""
    try:
        d = recordings_dir()
        # Microsecond timestamp + a collision guard, so rapid dictations never
        # overwrite each other.
        base = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        path = d / f"{base}.wav"
        i = 1
        while path.exists():
            path = d / f"{base}_{i}.wav"
            i += 1
        path.write_bytes(wav_bytes)
        _prune(d, keep_last)
        return path
    except Exception as e:
        print(f"⚠️ could not save recording: {e}")
        return None


def _prune(d: Path, keep_last: int) -> None:
    files = sorted(d.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[max(keep_last, 1) :]:
        with contextlib.suppress(Exception):
            old.unlink()


def meeting_sessions() -> dict[str, list[Path]]:
    """Meeting recordings grouped into sessions: {start timestamp: [files]}.

    Files that don't match the capture's own naming are ignored on purpose —
    whatever else the user put in that folder is not ours to delete.
    """
    out: dict[str, list[Path]] = {}
    with contextlib.suppress(Exception):
        for p in _MEETINGS.glob("*.wav"):
            m = _MEETING_FILE.match(p.name)
            if m is not None:
                out.setdefault(m.group(1), []).append(p)
    return out


def _session_mtime(files: list[Path]) -> float:
    stamps = []
    for f in files:
        with contextlib.suppress(Exception):
            stamps.append(f.stat().st_mtime)
    return max(stamps, default=0.0)


def prune_meetings(keep_last: int) -> None:
    """Keep the newest *keep_last* meeting SESSIONS; 0 (MEETING_KEEP_ALL) keeps all.

    Whole sessions, never single files: a meeting is a mic/sys pair (plus the
    suffixed pairs a recover-restart added), so deleting file-by-file would make
    "last 5" mean two and a half meetings and leave halves of conversations
    behind. Called when a meeting ends, after its outcome has been reported.
    """
    if keep_last <= MEETING_KEEP_ALL:
        return
    try:
        sessions = sorted(meeting_sessions().values(), key=_session_mtime, reverse=True)
        for files in sessions[keep_last:]:
            for f in files:
                with contextlib.suppress(Exception):
                    f.unlink()
    except Exception as e:
        print(f"⚠️ could not prune meeting recordings: {e}")
