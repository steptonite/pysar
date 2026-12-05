"""Dictation pill: the logic that has no GUI in it (testable without AppKit).

The pill itself is drawn by backend/_hud.py; everything that decides *what* it
says lives here:

- PillState     — the one explicit enum of pill states.
- LastText      — the single most recent dictation (text, app, time, inserted),
                  in memory and in one file that is overwritten, never a journal.
- SilenceWatch  — "bars have not moved for >2 s" -> mic-silent.
- CancelWindow  — Esc keeps the recorded audio for a few seconds so "Undo" can
                  still recognize and insert it.
- judge_paste   — honest verdict on a Cmd+V from before/after field readings.
- autostop_due  — anti-stuck Caps Lock.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path


class PillState(str, Enum):
    LISTENING = "listening"
    RECOGNIZING = "recognizing"
    ENHANCING = "enhancing"
    BUFFERING = "buffering"
    INSERTED = "inserted"
    CLIPBOARD = "clipboard"  # paste failed, text is on the clipboard (toast with buttons)
    CANCELLED = "cancelled"  # Esc pressed, "Undo" offered
    MIC_SILENT = "mic-silent"
    TEXTCARD = "textcard"  # recognized, but no input field: card with the text + buttons
    ERROR = "error"

    @classmethod
    def coerce(cls, value) -> PillState:
        """Accept an enum, its value, or an old HUD string. Unknown -> ERROR (never
        silently LISTENING: a mislabelled failure would read as "mic is open")."""
        if isinstance(value, cls):
            return value
        with contextlib.suppress(ValueError):
            return cls(str(value))
        return cls.ERROR


# States where the user can click something (buttons) — the panel takes mouse
# events there, still without ever becoming key.
CLICKABLE_STATES = frozenset({PillState.LISTENING, PillState.CLIPBOARD, PillState.TEXTCARD, PillState.CANCELLED, PillState.MIC_SILENT})
# States in which Esc cancels the take (the pill is "alive" and a take exists).
ESC_STATES = frozenset({PillState.LISTENING, PillState.RECOGNIZING, PillState.MIC_SILENT})


# ── Last dictation ───────────────────────────────────────────────────────────
@dataclass
class LastDictation:
    text: str
    app: str
    at: float
    inserted: bool


class LastText:
    """Only the LAST text, overwritten each time. File mode 0600; not a journal."""

    def __init__(self, path: Path | None = None):
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._cur: LastDictation | None = None
        self._loaded = False

    def set(self, text: str, app: str = "?", inserted: bool = False, at: float | None = None):
        text = (text or "").strip()
        if not text:
            return None  # an empty/silent take must not wipe the previous good text
        rec = LastDictation(text=text, app=app or "?", at=at or time.time(), inserted=inserted)
        with self._lock:
            self._cur, self._loaded = rec, True
            self._write(rec)
        return rec

    def mark_inserted(self, inserted: bool) -> None:
        with self._lock:
            if self._cur is not None:
                self._cur.inserted = inserted
                self._write(self._cur)

    def get(self) -> LastDictation | None:
        with self._lock:
            if not self._loaded:
                self._loaded = True
                self._cur = self._read()
            return self._cur

    def _write(self, rec: LastDictation) -> None:
        if self._path is None:
            return
        with contextlib.suppress(Exception):
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(asdict(rec), f, ensure_ascii=False)
            os.replace(tmp, self._path)

    def _read(self) -> LastDictation | None:
        if self._path is None:
            return None
        try:
            d = json.loads(self._path.read_text(encoding="utf-8"))
            return LastDictation(
                text=str(d["text"]),
                app=str(d.get("app", "?")),
                at=float(d.get("at", 0.0)),
                inserted=bool(d.get("inserted", False)),
            )
        except Exception:
            return None


# ── Silence ──────────────────────────────────────────────────────────────────
class SilenceWatch:
    """Feed it the mic level ~10x/s. `silent` turns True once the level has stayed
    below `floor` for `after` seconds, and False again at the first live sample."""

    def __init__(self, after: float = 2.0, floor: float = 0.0015):
        self.after, self.floor = after, floor
        self._quiet_since: float | None = None
        self.silent = False

    def reset(self) -> None:
        self._quiet_since, self.silent = None, False

    def feed(self, level: float, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if level >= self.floor:
            self._quiet_since, self.silent = None, False
        else:
            if self._quiet_since is None:
                self._quiet_since = now
            self.silent = (now - self._quiet_since) >= self.after
        return self.silent


def level_to_height(rms: float, floor_db: float = -60.0) -> float:
    """RMS (0..1) -> bar height 0..1 on a dB scale (speech sits around -40..-15 dB)."""
    import math

    if rms <= 1e-6:
        return 0.0
    db = 20.0 * math.log10(rms)
    return max(0.0, min(1.0, (db - floor_db) / (-6.0 - floor_db)))


# ── Cancel / Undo ────────────────────────────────────────────────────────────
class CancelWindow:
    """Holds the audio of a cancelled take for `ttl` seconds."""

    def __init__(self, ttl: float = 5.0):
        self.ttl = ttl
        self._wav: bytes | None = None
        self._until = 0.0
        self._lock = threading.Lock()

    def arm(self, wav: bytes | None, now: float | None = None) -> bool:
        """Remember `wav`. No audio (too short, <0.5 s) -> nothing to undo, False."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if not wav:
                self._wav = None
                return False
            self._wav, self._until = wav, now + self.ttl
            return True

    def remaining(self, now: float | None = None) -> float:
        now = time.monotonic() if now is None else now
        with self._lock:
            return max(0.0, self._until - now) if self._wav else 0.0

    def undo(self, now: float | None = None) -> bytes | None:
        """The audio if still inside the window (and forget it), else None."""
        now = time.monotonic() if now is None else now
        with self._lock:
            wav, ok = self._wav, self._wav is not None and now <= self._until
            self._wav = None
            return wav if ok else None

    def expire(self) -> None:
        with self._lock:
            self._wav = None


# ── Honest paste ─────────────────────────────────────────────────────────────
def judge_paste(before: str | None, after: str | None, text: str) -> str:
    """Verdict on a Cmd+V from two readings of the focused field's value.

    "inserted"  — the value changed / now contains our text
    "failed"    — both readings exist and nothing changed: the paste went nowhere
    "unknown"   — a reading is missing (Electron, terminals): never claim failure
                  on no evidence (07.08.2026: a false negative sends a whole take
                  to the clipboard and the user sees an empty field)."""
    if before is None or after is None:
        return "unknown"
    needle = (text or "").strip()[:24]
    if after != before and (not needle or needle in after):
        return "inserted"
    if after == before:
        return "failed"
    return "unknown"


# ── Чесна вставка, частина 2: куди взагалі можна вставляти ───────────────────
EDITABLE_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"})
# Ролі, які явно не поле вводу. AXWebArea/AXGroup навмисно НЕ тут: Electron і
# canvas-редактори (Docs) їх віддають і на справжніх полях — не хибити (07.08).
NONTEXT_ROLES = frozenset({
    "AXList", "AXOutline", "AXTable", "AXBrowser", "AXScrollArea", "AXRow",
    "AXCell", "AXImage", "AXButton", "AXToolbar", "AXSplitGroup", "AXDesktop",
    "AXStaticText", "AXMenuItem", "AXMenuBar", "AXWindow", "AXApplication",
})
STRICT_BUNDLES = frozenset({"com.apple.finder"})


def classify_focus(bundle_id: str | None, is_self: bool, role: str | None, writable: bool) -> str:
    """«text» | «not_text» | «unknown» для фокусу цільового застосунку.

    05.12.2026: Finder, робочий стіл і власне вікно Писаря казали «Вставлено»,
    хоч нікуди не вставили. Для них (STRICT) без справжнього поля — завжди
    «not_text»; для решти — лише за явною не-текстовою роллю, інакше «unknown»
    (і вставка йде як раніше)."""
    if is_self:
        return "not_text"  # вікно Писаря: усередині веб-в'ю поле не прочитати — картка
    if role in EDITABLE_ROLES or writable:
        return "text"
    if bundle_id in STRICT_BUNDLES:
        return "not_text"
    if role in NONTEXT_ROLES:
        return "not_text"
    return "unknown"


FULL_TEXT_H = 140.0  # height of the expanded text area (scrolls inside)


def scroll_offset(cur: float, delta: float, maxoff: float) -> float:
    """New scroll offset (0..maxoff) after a wheel `delta` (positive = content moves down)."""
    if maxoff <= 0:
        return 0.0
    return max(0.0, min(maxoff, cur - delta))


def pick_paste_target(cur: dict, cur_is_self: bool, remembered, rebuild):
    """Target for "paste again". When the click came through our own UI the frontmost
    app is Pysar itself and every paste is judged "not a text field" (05.12.2026:
    «Вставити ще раз» ніде нічого не вставляє). Then go back to the last EXTERNAL
    app seen at capture time; `rebuild(app)` -> target dict | None."""
    if not cur_is_self or remembered is None:
        return cur
    try:
        back = rebuild(remembered)
    except Exception:  # noqa: BLE001
        back = None
    return back or cur


def autostop_due(started: float, now: float, minutes: float) -> bool:
    return minutes > 0 and (now - started) >= minutes * 60.0


# ── Pill content model (GUI-free; _hud.py only draws it) ──────────────────────
def live_tail(text: str, limit: int = 96) -> str:
    """The end of a running transcript for the pill: cut at a word boundary from
    the start, with a leading ellipsis (the newest words stay visible)."""
    t = " ".join((text or "").split())
    if len(t) <= limit:
        return t
    t = t[-limit:]
    cut = t.find(" ")
    return "…" + (t[cut + 1:] if 0 <= cut < 24 else t)


def fmt_timer(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def pill_model(state, lang: str = "uk", **ctx) -> dict:
    """What the pill shows for `state`. Returns {"layout": "pill"|"card", "width":
    float|None, "rows": [[element, …], …]}. Elements are tuples whose first item
    names the kind: icon, bars, flag, timer, esc, stack, text, sep, kbd, button,
    ring, progress, preview, spacer. Texts come from i18n (uk/en).

    ctx: levels (list 0..1), elapsed (s), flag (lang code), app, n, sec, title, sub,
         preview, progress (0..1 | None), ring (0..1), keys (hotkey label)."""
    from .i18n import t

    st = PillState.coerce(state)
    _ = lambda k, **kw: t(lang, k, **kw)  # noqa: E731
    keys = ctx.get("keys", "⌃⌘V")
    title, sub = ctx.get("title"), ctx.get("sub")

    if st is PillState.LISTENING:
        head = [
            ("icon", "rec", "stop"),
            ("bars", ctx.get("levels") or [], False),
            ("flag", ctx.get("flag", "auto")),
            ("timer", fmt_timer(ctx.get("elapsed", 0))),
            ("esc",),
        ]
        live = live_tail(ctx.get("live", ""))
        if live:  # streaming: the words so far, under the bars
            expanded = bool(ctx.get("expanded"))
            # card: expand toggle + esc pushed to the right edge, one centred row
            head = head[:-1] + [("spacer",), ("expand", expanded), ("esc",)]
            if expanded:  # whole text, fixed height, scrolls (05.12.2026)
                full = " ".join((ctx.get("live") or "").split())
                return {"layout": "card", "width": 440.0, "rows": [head, [("full", full, FULL_TEXT_H)]]}
            return {"layout": "card", "width": 340.0, "rows": [head, [("live", live, 2)]]}
        return {"layout": "pill", "width": None, "rows": [head]}
    if st is PillState.MIC_SILENT:
        return {
            "layout": "pill",
            "width": None,
            "rows": [
                [
                    ("icon", "warn", "mic"),
                    ("bars", [], True),
                    ("text", title or _("pill.micSilent"), True),
                    ("button", "pick_mic", _("pill.pickMic"), True),
                ]
            ],
        }
    if st is PillState.CANCELLED:
        return {
            "layout": "pill",
            "width": None,
            "rows": [
                [
                    ("icon", "neutral", "x"),
                    ("text", title or _("pill.cancelled"), True),
                    ("button", "undo", _("pill.undo"), True),
                    ("ring", ctx.get("ring", 1.0), str(int(ctx.get("secs_left", 5)))),
                ]
            ],
        }
    if st is PillState.INSERTED:
        app = ctx.get("app")
        label = title or (_("pill.insertedIn", app=app) if app and app != "?" else _("pill.insertedHere"))
        return {
            "layout": "pill",
            "width": None,
            "rows": [
                [
                    ("icon", "ok", "check"),
                ]
                + ([("fly", ctx["fly"])] if ctx.get("fly") else [])
                + [
                    ("text", label, True),
                    ("sep",),
                    ("text", _("pill.again"), False),
                    ("kbd", keys),
                ]
            ],
        }
    if st in (PillState.RECOGNIZING, PillState.ENHANCING, PillState.BUFFERING):
        if st is PillState.RECOGNIZING:
            head = title or _("pill.recognizing")
            subt = sub if sub is not None else (
                _("pill.recognizingSub", sec=int(ctx.get("sec", 0))) if ctx.get("sec") else ""
            )
            icon = ("icon", "warn" if ctx.get("icon") == "thermo" else "neutral", ctx.get("icon") or "wave")
        elif st is PillState.ENHANCING:
            head, subt, icon = title or _("pill.enhancing"), sub or _("pill.enhancingSub"), ("icon", "acc", "spark")
        else:
            head = title or _("pill.buffering")
            subt = sub if sub is not None else _("pill.bufferingSub", n=ctx.get("n", 0))
            icon = ("icon", "acc", "paste")
        rows = [
            [icon, ("stack", head, subt), ("spacer",)] + ([("esc",)] if ctx.get("esc", True) else []),
            [("progress", ctx.get("progress"))],
        ]
        live = live_tail(ctx.get("live", ""))
        if live and st is PillState.BUFFERING:
            rows.insert(1, [("live", live, 2)])
        return {"layout": "card", "width": 300.0, "rows": rows}
    if st is PillState.CLIPBOARD:
        return {
            "layout": "card",
            "width": 440.0,
            "rows": [
                [("icon", "warn", "warn"), ("stack", title or _("pill.clipboard"), sub or _("pill.clipboardSub"))],
                [
                    ("preview", ctx.get("preview", "")),
                    ("button", "copy", _("pill.copy"), False),
                    ("button", "paste_again", _("pill.pasteAgain"), True),
                ],
            ],
        }
    if st is PillState.TEXTCARD:
        body = " ".join((ctx.get("text") or "").split())
        if len(body) > 260:
            body = body[:259].rstrip() + "…"
        return {
            "layout": "card",
            "width": 440.0,
            "rows": [
                [("icon", "acc", "paste"), ("stack", title or _("pill.textReady"), sub or _("pill.textReadySub")),
                 ("spacer",), ("close",)],
                [("live", body, min(4, max(1, -(-len(body) // 56))))],
                [("spacer",), ("button", "copy", _("pill.copy"), False), ("button", "paste_again", _("pill.paste"), True)],
            ],
        }
    # ERROR
    return {
        "layout": "card",
        "width": 340.0,
        "rows": [[("icon", "warn", "warn"), ("stack", title or _("pill.error"), sub or "")]],
    }
