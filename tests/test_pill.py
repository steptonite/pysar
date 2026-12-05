"""Dictation pill (04.12.2026): state enum, the last text, Esc/Undo, silence,
honest paste. No GUI: AppKit objects are mocked or absent."""

import json
import os
import stat
import sys
import types

import pytest

from pysar import pill
from pysar.i18n import t
from pysar.pill import (
    CancelWindow,
    LastText,
    PillState,
    SilenceWatch,
    autostop_due,
    judge_paste,
    level_to_height,
    pill_model,
)


# ── enum ─────────────────────────────────────────────────────────────────────
def test_enum_has_exactly_the_ten_states():
    assert {s.value for s in PillState} == {
        "listening", "recognizing", "enhancing", "buffering", "inserted",
        "clipboard", "cancelled", "mic-silent", "error", "textcard",
    }  # fmt: skip


def test_coerce_accepts_legacy_strings_and_unknown_is_error():
    assert PillState.coerce("listening") is PillState.LISTENING
    assert PillState.coerce(PillState.INSERTED) is PillState.INSERTED
    assert PillState.coerce("whatever") is PillState.ERROR  # never silently "listening"


@pytest.mark.parametrize("lang", ["uk", "en"])
@pytest.mark.parametrize("state", list(PillState))
def test_every_state_has_a_model_with_real_text(state, lang):
    m = pill_model(state, lang, app="Notes", n=2, sec=5, levels=[0.5], preview="abc")
    assert m["layout"] in ("pill", "card") and m["rows"]
    texts = []
    for row in m["rows"]:
        for e in row:
            texts += [x for x in e[1:] if isinstance(x, str)]
    assert all("pill." not in x for x in texts)  # no raw i18n key leaked
    assert any(texts) or state is PillState.LISTENING


def test_i18n_pill_keys_exist_in_both_languages():
    from pysar.i18n import _EN, _UK

    keys = [k for k in _UK if k.startswith("pill.") or k in ("tray.pasteLast", "tray.pasteLastNone")]
    assert len(keys) >= 20
    assert [k for k in keys if k not in _EN] == []


def test_inserted_names_the_app_and_the_hotkey():
    m = pill_model(PillState.INSERTED, "uk", app="Notes", keys="⌃⌘V")
    flat = [e for row in m["rows"] for e in row]
    assert ("text", t("uk", "pill.insertedIn", app="Notes"), True) in flat
    assert ("kbd", "⌃⌘V") in flat


def test_esc_key_shown_only_when_esc_works():
    with_esc = pill_model(PillState.RECOGNIZING, "uk")["rows"][0]
    no_esc = pill_model(PillState.RECOGNIZING, "uk", esc=False)["rows"][0]
    assert ("esc",) in with_esc and ("esc",) not in no_esc


def test_clipboard_toast_has_both_buttons():
    flat = [e for row in pill_model(PillState.CLIPBOARD, "en")["rows"] for e in row]
    ids = {e[1] for e in flat if e[0] == "button"}
    assert ids == {"copy", "paste_again"}


# ── last text ────────────────────────────────────────────────────────────────
def test_last_text_memory_and_overwrite(tmp_path):
    p = tmp_path / "last.json"
    lt = LastText(p)
    assert lt.get() is None
    lt.set("перший", "Notes", True, at=1.0)
    lt.set("другий", "Safari", False, at=2.0)
    cur = lt.get()
    assert (cur.text, cur.app, cur.inserted, cur.at) == ("другий", "Safari", False, 2.0)
    # one record, overwritten — not a journal
    assert json.loads(p.read_text()) == {"text": "другий", "app": "Safari", "at": 2.0, "inserted": False}
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600


def test_last_text_survives_restart_and_ignores_empty(tmp_path):
    p = tmp_path / "x" / "last.json"
    LastText(p).set("привіт", "Mail", True)
    again = LastText(p)
    assert again.get().text == "привіт"
    assert again.set("   ", "Mail", True) is None  # a silent take must not wipe it
    assert again.get().text == "привіт"


def test_last_text_corrupt_file_is_none(tmp_path):
    p = tmp_path / "last.json"
    p.write_text("{not json")
    assert LastText(p).get() is None


def test_last_text_mark_inserted(tmp_path):
    lt = LastText(tmp_path / "l.json")
    lt.set("a", "A", False)
    lt.mark_inserted(True)
    assert LastText(tmp_path / "l.json").get().inserted is True


# ── silence ──────────────────────────────────────────────────────────────────
def test_silence_after_two_seconds_and_recovers():
    w = SilenceWatch(after=2.0, floor=0.001)
    assert w.feed(0.0, now=0.0) is False
    assert w.feed(0.0, now=1.9) is False
    assert w.feed(0.0, now=2.0) is True
    assert w.feed(0.05, now=2.1) is False  # a live sample clears it at once
    assert w.feed(0.0, now=2.2) is False  # and the clock restarts


def test_level_to_height_is_monotonic_and_bounded():
    vals = [level_to_height(x) for x in (0.0, 0.0005, 0.005, 0.05, 0.5, 1.0)]
    assert vals == sorted(vals) and vals[0] == 0.0 and vals[-1] <= 1.0


# ── Esc / Undo ───────────────────────────────────────────────────────────────
def test_undo_returns_audio_inside_window_only_once():
    c = CancelWindow(ttl=5.0)
    assert c.arm(b"wav", now=100.0)
    assert c.remaining(now=102.0) == pytest.approx(3.0)
    assert c.undo(now=103.0) == b"wav"
    assert c.undo(now=103.1) is None  # consumed


def test_undo_after_expiry_is_none():
    c = CancelWindow(ttl=5.0)
    c.arm(b"wav", now=0.0)
    assert c.undo(now=5.5) is None


def test_too_short_take_offers_no_undo():
    c = CancelWindow()
    assert c.arm(None) is False
    assert c.remaining() == 0.0


# ── auto-stop ────────────────────────────────────────────────────────────────
def test_autostop_due():
    assert not autostop_due(0, 599, 10)
    assert autostop_due(0, 600, 10)
    assert not autostop_due(0, 10_000, 0)  # 0 = off


# ── honest paste ─────────────────────────────────────────────────────────────
def test_judge_paste():
    assert judge_paste("abc", "abc hello world", "hello world") == "inserted"
    assert judge_paste("abc", "abc", "hello world") == "failed"
    assert judge_paste(None, "x", "hello") == "unknown"  # unreadable ≠ failed
    assert judge_paste("abc", None, "hello") == "unknown"


darwin = pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only backend")


class _App:
    def processIdentifier(self):
        return 1

    def activateWithOptions_(self, _o):
        pass


def _paster(before, after, monkeypatch):
    from pysar.backend import Paster

    p = Paster()
    store = {"clip": b"old"}
    p._read_clipboard = lambda: store["clip"]
    p._write_clipboard = lambda d: store.__setitem__("clip", d)
    p._frontmost_pid = lambda: 1
    p._overlay_capturing_keys = lambda: None
    p._press_cmd_v = lambda: None
    p._capture_focused_ax = lambda app: object()
    p._ax_insert = lambda el, text: False  # force the ⌘V path
    vals = iter([before] + [after] * 100)
    p._ax_value = lambda el: next(vals)
    monkeypatch.setattr("pysar.backend._macos.time.sleep", lambda s: None)
    return p, store


@darwin
def test_paste_reports_failure_when_field_unchanged(monkeypatch):
    p, store = _paster("abc", "abc", monkeypatch)
    target = {"app": _App(), "ax": object(), "name": "Safari"}
    assert p.paste_text("hello world", target) is False
    assert p.last_verdict == "failed"
    assert store["clip"] == b"hello world"  # NOT restored: text stays for ⌘V


@darwin
def test_paste_ok_when_field_changed(monkeypatch):
    p, _ = _paster("abc", "abc hello world", monkeypatch)
    target = {"app": _App(), "ax": object(), "name": "Notes"}
    assert p.paste_text("hello world", target) is True
    assert p.last_verdict == "inserted"


@darwin
def test_paste_never_claims_failure_on_unreadable_field(monkeypatch):
    p, _ = _paster(None, None, monkeypatch)
    target = {"app": _App(), "ax": object(), "name": "Claude"}
    assert p.paste_text("hello world", target) is True
    assert p.last_verdict == "unknown"


# ── app logic with mocks (no GUI, no audio) ──────────────────────────────────
class _Tray:
    def __init__(self):
        self.pills, self.hidden, self.armed = [], 0, False

    def show_pill(self, state, **ctx):
        self.pills.append((PillState.coerce(state), ctx))

    def hide_hud(self):
        self.hidden += 1

    def arm_escape(self, cb):
        self.armed = True

    def disarm_escape(self):
        self.armed = False

    def set_title(self, *_):
        pass

    def set_status(self, *_):
        pass


class _Rec:
    def __init__(self, wav=b"w" * 64000):
        self.wav, self.cancelled = wav, 0

    def cancel(self):
        self.cancelled += 1
        return self.wav


def _typer(tmp_path, wav=b"w" * 64000):
    import threading

    from pysar.app import VoiceTyper

    v = VoiceTyper.__new__(VoiceTyper)
    v._tray, v._recorder = _Tray(), _Rec(wav)
    v._last = LastText(tmp_path / "l.json")
    v._cancel = CancelWindow(5.0)
    v._pill_gen, v._cancel_req, v._busy, v._recording = 0, False, False, True
    v._streaming, v._autostop_timer = False, None
    v._ticker_stop = threading.Event()
    v._ui_lang, v._mode = "uk", "uk"
    v._first_typed, v._buffered, v._seg_queue, v._seg_worker = False, [], None, None
    v._idle_title = lambda: "x"
    return v


def test_esc_while_listening_keeps_audio_for_undo(tmp_path):
    v = _typer(tmp_path)
    v._on_esc()
    assert v._recorder.cancelled == 1 and v._recording is False and v._busy is False
    assert v._tray.pills[-1][0] is PillState.CANCELLED
    assert v._cancel.undo() == b"w" * 64000


def test_esc_on_sub_half_second_take_drops_silently(tmp_path):
    v = _typer(tmp_path, wav=None)
    v._on_esc()
    assert not v._tray.pills or v._tray.pills[-1][0] is not PillState.CANCELLED
    assert v._tray.hidden >= 1


def test_esc_while_recognizing_sets_the_cancel_flag(tmp_path):
    v = _typer(tmp_path)
    v._recording, v._busy = False, True
    v._on_esc()
    assert v._cancel_req is True and v._recorder.cancelled == 0


def test_esc_in_streaming_after_typing_offers_no_undo(tmp_path):
    v = _typer(tmp_path)
    v._streaming, v._first_typed = True, True
    v._on_esc()
    assert v._cancel.remaining() == 0.0  # typed sentences can't be taken back


def test_undo_action_reprocesses_the_saved_audio(tmp_path):
    v = _typer(tmp_path)
    v._recording = False
    got = []
    v._paster = types.SimpleNamespace(capture_target=lambda: {"name": "Notes"})
    v._process_wav = lambda wav: got.append(wav)
    v._cancel.arm(b"audio")
    v._on_pill_action("undo")
    import time

    for _ in range(50):
        if got:
            break
        time.sleep(0.02)
    assert got == [b"audio"]


def test_undo_after_expiry_does_nothing(tmp_path):
    v = _typer(tmp_path)
    v._process_wav = lambda wav: pytest.fail("must not run")
    v._on_pill_action("undo")  # nothing armed
    assert v._busy is False


class _Paster:
    def __init__(self, ok):
        self.ok, self.clip = ok, None

    def capture_target(self):
        return {"name": "Safari"}

    def paste_text(self, text, target):
        return self.ok

    def set_clipboard(self, text):
        self.clip = text


def test_deliver_inserted_records_last_and_shows_inserted(tmp_path):
    v = _typer(tmp_path)
    v._paster = _Paster(True)
    v._pill_hide_later = lambda *a: None
    assert v._deliver("привіт світе", {"name": "Notes"}) is True
    assert v._tray.pills[-1][0] is PillState.INSERTED
    cur = v._last.get()
    assert (cur.text, cur.app, cur.inserted) == ("привіт світе", "Notes", True)


def test_deliver_failure_shows_clipboard_toast_and_keeps_text(tmp_path):
    v = _typer(tmp_path)
    v._paster = _Paster(False)
    v._pill_hide_later = lambda *a: None
    assert v._deliver("привіт світе", {"name": "Safari"}) is False
    state, ctx = v._tray.pills[-1]
    assert state is PillState.CLIPBOARD and "привіт" in ctx["preview"]
    assert v._last.get().inserted is False


def test_paste_last_with_nothing_says_so(tmp_path):
    v = _typer(tmp_path)
    v._pill_hide_later = lambda *a: None
    v._on_paste_last()
    state, ctx = v._tray.pills[-1]
    assert state is PillState.ERROR and ctx["title"] == t("uk", "pill.nothingLast")


def test_paste_last_pastes_the_stored_text(tmp_path):
    v = _typer(tmp_path)
    v._last.set("той самий текст", "Notes", True)
    pasted = []
    v._paster = types.SimpleNamespace(
        capture_target=lambda: {"name": "Mail"},
        paste_text=lambda text, target: pasted.append((text, target["name"])) or True,
    )
    v._pill_hide_later = lambda *a: None
    v._on_paste_last()
    assert pasted == [("той самий текст", "Mail")]
    assert v._last.get().app == "Mail"


def test_copy_action_puts_last_text_on_clipboard(tmp_path):
    v = _typer(tmp_path)
    v._last.set("скопіюй мене", "Notes", False)
    v._paster = _Paster(True)
    v._on_pill_action("copy")
    assert v._paster.clip == "скопіюй мене"


def test_autostop_shows_note_then_stops(tmp_path, monkeypatch):
    import pysar.app as app

    v = _typer(tmp_path)
    v._rec_started = 0.0
    toggled = []
    v._on_toggle = lambda: toggled.append(1)
    monkeypatch.setattr(app.time, "sleep", lambda s: None)
    monkeypatch.setattr(app.time, "time", lambda: 10_000.0)
    v._autostop()
    assert v._tray.pills[-1][0] is PillState.ERROR and toggled == [1]


def test_autostop_ignored_when_not_recording(tmp_path):
    v = _typer(tmp_path)
    v._recording = False
    v._on_toggle = lambda: pytest.fail("must not toggle")
    v._autostop()


# ── hotkey is configurable and conflict-free ─────────────────────────────────
def test_paste_last_hotkey_in_config_and_no_conflict():
    from pysar import config

    hk = config.PASTE_LAST_HOTKEY
    assert hk == {"keycode": 9, "mods": ["control", "command"]}
    taken = [(h["keycode"], frozenset(h.get("mods", []))) for h in config.DEFAULT_LANG_HOTKEYS]
    taken.append((config.DEFAULT_HOTKEY["keycode"], frozenset(config.DEFAULT_HOTKEY["mods"])))
    assert (hk["keycode"], frozenset(hk["mods"])) not in taken


def test_recorder_level_is_zero_when_idle():
    from pysar.recorder import AudioRecorder

    r = AudioRecorder()
    assert r.level() == 0.0 and r.is_recording() is False
    assert r.cancel() is None  # nothing recorded: no audio, no crash


_ = pill  # keep the module import explicit for readers
