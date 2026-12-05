"""Tray v4 state: everything the menu-bar popover shows, with no GUI in it.

One explicit state (``TrayState``) is the single source of truth for the hero line
of the popover. ``Tray`` stores it (see backend/_macos.py) and hands it to
``build_snapshot``, which assembles the JSON the page draws. Both are pure, so
tests run them without AppKit.

Writers of the state, latest write wins:
  - Tray.set_state(kind, ...)        explicit (whisper down, mic error ...)
  - Tray.show_pill(PillState)        the dictation pill is already explicit
  - Tray.set_status / set_title      legacy status line -> ``kind_from_legacy``
The meeting is a second axis (idle / active / stopping) merged by ``resolve_kind``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum

from .pill import PillState


class TrayKind(str, Enum):
    READY = "ready"
    RECORDING = "recording"  # dictation take is open
    RECOGNIZING = "recognizing"
    ENHANCING = "enhancing"
    BUFFERING = "buffering"
    MEETING = "meeting"  # meeting capture runs
    MEETING_STOPPING = "meeting_stopping"
    STARTING = "starting"  # recognition server is coming up
    COOLING = "cooling"  # thermal pause
    ERROR = "error"


# Error codes: pick the title/sub/action row in the page. "other" shows the raw text.
ERR_WHISPER = "whisper_down"
ERR_MIC = "mic"
ERR_SILENT = "mic_silent"
ERR_OTHER = "other"
# Action the single big button of the error state triggers (page action name).
ERR_ACTION = {ERR_WHISPER: "start_whisper", ERR_MIC: "pick_mic", ERR_SILENT: "pick_mic"}

_WORKING = (
    TrayKind.RECOGNIZING,
    TrayKind.ENHANCING,
    TrayKind.BUFFERING,
    TrayKind.STARTING,
    TrayKind.COOLING,
    TrayKind.MEETING_STOPPING,
)


# Chip labels for the language grid (3 columns, ~55 px of text): short, in the UI's script.
LANG_SHORT = {
    "uk": "Укр", "ru": "Рос", "en": "Eng", "translate": "→ En", "auto": "Авто",
    "de": "Deu", "fr": "Fra", "es": "Esp", "it": "Ita", "pt": "Por", "nl": "Nld",
    "pl": "Pol", "ja": "日本語", "zh": "中文", "ko": "한국어", "tr": "Tür",
    "th": "ไทย", "vi": "Việt", "ar": "عربي",
}


@dataclass
class TrayState:
    kind: TrayKind = TrayKind.READY
    code: str = ""  # error code, only for ERROR
    text: str = ""  # raw status line (already without its leading emoji) for ERROR/other
    since: float | None = None  # wall clock the state began (RECORDING timer)

    def dot(self) -> str:
        """CSS class of the state dot: '' green, 'w' working, 'r' problem, 'r rec' live."""
        if self.kind is TrayKind.ERROR:
            return "r"
        if self.kind in (TrayKind.RECORDING, TrayKind.MEETING):
            return "r rec"
        if self.kind in _WORKING:
            return "w"
        return ""


_STATUS_LEAD = "●⏳⚠️🎧🔁🌡🗣🎙📋✍💾🎛👤🚀🎤️ "


def strip_status(status: str) -> str:
    """The status line without its leading emoji — the dot already says it."""
    from .i18n import strip_emoji

    return strip_emoji(status.lstrip(_STATUS_LEAD)) or status


def kind_from_legacy(title: str, status: str, meeting_mode: str = "idle") -> TrayState:
    """Map the old (menu-bar title, status line) pair to a state. Used only by the
    writers that still speak in strings; the new ones call Tray.set_state."""
    s = status.lstrip()
    if s.startswith("⚠") or title.startswith("⚠"):
        return TrayState(TrayKind.ERROR, ERR_OTHER, strip_status(status))
    if title.startswith("🔴") or s.startswith("●"):
        return TrayState(TrayKind.RECORDING, since=time.time())
    if s.startswith("🌡"):
        return TrayState(TrayKind.COOLING)
    if s.startswith("🔁"):
        return TrayState(TrayKind.STARTING)
    if title.startswith("✨"):
        return TrayState(TrayKind.ENHANCING)
    if s.startswith("📋"):
        return TrayState(TrayKind.BUFFERING)
    if s.startswith(("⏳", "🗣")) or title.startswith("⏳"):
        if meeting_mode == "stopping":
            return TrayState(TrayKind.MEETING_STOPPING)
        return TrayState(TrayKind.RECOGNIZING, "voices" if s.startswith("🗣") else "")
    return TrayState(TrayKind.READY)


_PILL_KIND = {
    PillState.LISTENING: TrayKind.RECORDING,
    PillState.RECOGNIZING: TrayKind.RECOGNIZING,
    PillState.ENHANCING: TrayKind.ENHANCING,
    PillState.BUFFERING: TrayKind.BUFFERING,
    PillState.INSERTED: TrayKind.READY,
    PillState.CLIPBOARD: TrayKind.READY,  # the text is safe on the clipboard
    PillState.CANCELLED: TrayKind.READY,
}


def state_from_pill(pill, prev: TrayState | None = None, now: float | None = None, **ctx) -> TrayState:
    """The tray state that goes with a dictation-pill state."""
    ps = PillState.coerce(pill)
    now = time.time() if now is None else now
    if ps is PillState.MIC_SILENT:
        return TrayState(TrayKind.ERROR, ERR_SILENT)
    if ps is PillState.ERROR:
        return TrayState(TrayKind.ERROR, ERR_OTHER, str(ctx.get("title") or ""))
    kind = _PILL_KIND[ps]
    since = None
    if kind is TrayKind.RECORDING:
        # keep the start of the take across the ~10 Hz pill refreshes
        keep = prev is not None and prev.kind is TrayKind.RECORDING and prev.since
        since = prev.since if keep else now - float(ctx.get("elapsed") or 0.0)
    return TrayState(kind, since=since)


def resolve_kind(dictation: TrayState, meeting_mode: str) -> TrayState:
    """Merge the dictation state with the meeting axis into the one the hero shows.
    A problem always wins; the meeting wins over an idle/working dictation state."""
    if dictation.kind is TrayKind.ERROR:
        return dictation
    if meeting_mode == "stopping":
        return TrayState(TrayKind.MEETING_STOPPING)
    if meeting_mode == "active":
        if dictation.kind in (TrayKind.RECORDING, TrayKind.RECOGNIZING, TrayKind.ENHANCING):
            return dictation  # a dictation take inside a meeting is what the user sees now
        return TrayState(TrayKind.MEETING)
    return dictation


def can_stop_dictation(st: TrayState) -> bool:
    """A dictation take is open (also while the mic is silent): «Stop dictation» is offered."""
    return st.kind is TrayKind.RECORDING or (st.kind is TrayKind.ERROR and st.code == ERR_SILENT)


# ── Page data ────────────────────────────────────────────────────────────────
def clock(ts: float) -> str:
    """HH:MM of the local time."""
    return time.strftime("%H:%M", time.localtime(ts))


def last_block(rec) -> dict | None:
    """The «last text» card from a pill.LastDictation (or None)."""
    if rec is None or not getattr(rec, "text", ""):
        return None
    return {
        "text": rec.text,
        "app": rec.app if rec.app and rec.app != "?" else "",
        "time": clock(rec.at) if rec.at else "",
        "inserted": bool(rec.inserted),
    }


@dataclass
class SnapshotInputs:
    """Plain data in, so the snapshot builds without a Tray (tests, screenshots)."""

    state: TrayState
    meeting_mode: str = "idle"  # idle | active | stopping
    meeting_elapsed: float | None = None  # seconds since the capture began
    meeting_levels: dict | None = None  # {"sys": 0..1, "mic": 0..1} — None when there is no data
    meeting_hidden: bool = False  # the floating island is switched off
    meeting_mic: bool = True  # capture mic too (False = system audio only)
    last: object = None  # pill.LastDictation | None
    hotkey: str = ""  # label of the dictation hotkey ("Caps Lock")
    langs: list = field(default_factory=list)  # [{code,label,short,key,on,fav}]
    profiles: dict = field(default_factory=dict)
    mics: list = field(default_factory=list)
    current_mic: str | None = None
    toggles: dict = field(default_factory=dict)  # enhance/streaming/save/diarize/meetMic -> bool
    shortcuts: list = field(default_factory=list)
    theme: str = "auto"
    ui: str = "uk"
    t: dict = field(default_factory=dict)
    now: float | None = None


def build_snapshot(inp: SnapshotInputs) -> dict:
    """JSON for window.pysarState(): one explicit `state` plus what each state needs."""
    now = time.time() if inp.now is None else inp.now
    st = resolve_kind(inp.state, inp.meeting_mode)
    elapsed = None
    if st.kind is TrayKind.MEETING and inp.meeting_elapsed is not None:
        elapsed = max(0, int(inp.meeting_elapsed))
    elif st.kind is TrayKind.RECORDING and st.since:
        elapsed = max(0, int(now - st.since))
    cur = next((x for x in inp.langs if x.get("on")), None)
    return {
        "state": {
            "kind": st.kind.value,
            "code": st.code,
            "text": st.text,
            "dot": st.dot(),
            "action": ERR_ACTION.get(st.code, "") if st.kind is TrayKind.ERROR else "",
            "elapsed": elapsed,
            "canStop": can_stop_dictation(inp.state),
        },
        "meeting": {
            "mode": inp.meeting_mode,
            "levels": inp.meeting_levels,
            "mic": bool(inp.meeting_mic),
            "hidden": bool(inp.meeting_hidden),
        },
        "hotkey": inp.hotkey,
        "last": last_block(inp.last),
        "lang": {"items": inp.langs, "cur": cur},
        "profiles": inp.profiles,
        "mics": inp.mics,
        "mic": inp.current_mic,
        "toggles": inp.toggles,
        "shortcuts": inp.shortcuts,
        "theme": inp.theme,
        "ui": inp.ui,
        "t": inp.t,
    }
