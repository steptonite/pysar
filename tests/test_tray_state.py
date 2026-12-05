"""Tray v4: explicit state, snapshot and page contract — no GUI (AppKit never imported)."""

import ast
import json
import re
from pathlib import Path

import pytest
from src.backend import tray_popover
from src.i18n import strings
from src.pill import LastDictation, PillState
from src.tray_state import (
    ERR_ACTION,
    ERR_MIC,
    ERR_OTHER,
    ERR_SILENT,
    ERR_WHISPER,
    SnapshotInputs,
    TrayKind,
    TrayState,
    build_snapshot,
    kind_from_legacy,
    resolve_kind,
    state_from_pill,
)

SRC = Path(__file__).resolve().parent.parent / "src"


# ── state ────────────────────────────────────────────────────────────────────
def test_dot_classes():
    assert TrayState(TrayKind.READY).dot() == ""
    assert TrayState(TrayKind.RECORDING).dot() == "r rec"
    assert TrayState(TrayKind.MEETING).dot() == "r rec"
    assert TrayState(TrayKind.ERROR, ERR_WHISPER).dot() == "r"
    for k in (TrayKind.RECOGNIZING, TrayKind.ENHANCING, TrayKind.BUFFERING,
              TrayKind.STARTING, TrayKind.COOLING, TrayKind.MEETING_STOPPING):
        assert TrayState(k).dot() == "w"


@pytest.mark.parametrize(
    "title,status,kind",
    [
        ("🎙", "Готово", TrayKind.READY),
        ("🔴", "● Запис…", TrayKind.RECORDING),
        ("⏳", "⏳ Розпізнаю…", TrayKind.RECOGNIZING),
        ("✨", "✨ Покращую", TrayKind.ENHANCING),
        ("🎙", "📋 Нема активного поля", TrayKind.BUFFERING),
        ("🎙", "🌡 Охолоджую", TrayKind.COOLING),
        ("🎙", "🔁 Піднімаю", TrayKind.STARTING),
        ("⚠️", "⚠️ Whisper не запущено", TrayKind.ERROR),
        ("🎙", "⚠️ Закоротко", TrayKind.ERROR),
        ("🎧", "🎧 Слухаю", TrayKind.READY),  # the meeting is its own axis
    ],
)
def test_kind_from_legacy(title, status, kind):
    assert kind_from_legacy(title, status).kind is kind


def test_legacy_error_text_has_no_emoji():
    st = kind_from_legacy("🎙", "⚠️ Закоротко")
    assert st.code == ERR_OTHER and st.text == "Закоротко"


def test_legacy_stopping_axis():
    assert kind_from_legacy("⏳", "⏳ Зупиняю", "stopping").kind is TrayKind.MEETING_STOPPING


@pytest.mark.parametrize(
    "pill,kind",
    [
        (PillState.LISTENING, TrayKind.RECORDING),
        (PillState.RECOGNIZING, TrayKind.RECOGNIZING),
        (PillState.ENHANCING, TrayKind.ENHANCING),
        (PillState.BUFFERING, TrayKind.BUFFERING),
        (PillState.INSERTED, TrayKind.READY),
        (PillState.CLIPBOARD, TrayKind.READY),
        (PillState.CANCELLED, TrayKind.READY),
        (PillState.MIC_SILENT, TrayKind.ERROR),
        (PillState.ERROR, TrayKind.ERROR),
        ("listening", TrayKind.RECORDING),  # old HUD strings still accepted
    ],
)
def test_state_from_pill(pill, kind):
    assert state_from_pill(pill).kind is kind


def test_pill_unknown_is_error_never_recording():
    assert state_from_pill("nonsense").kind is TrayKind.ERROR


def test_recording_since_survives_pill_refreshes():
    first = state_from_pill(PillState.LISTENING, None, now=1000.0, elapsed=0.0)
    again = state_from_pill(PillState.LISTENING, first, now=1003.0, elapsed=3.0)
    assert first.since == 1000.0 and again.since == 1000.0
    after_silence = state_from_pill(PillState.MIC_SILENT)
    assert after_silence.code == ERR_SILENT


def test_resolve_kind_precedence():
    ready, rec, err = TrayState(), TrayState(TrayKind.RECORDING), TrayState(TrayKind.ERROR, ERR_MIC)
    assert resolve_kind(ready, "active").kind is TrayKind.MEETING
    assert resolve_kind(ready, "stopping").kind is TrayKind.MEETING_STOPPING
    assert resolve_kind(rec, "active").kind is TrayKind.RECORDING  # a take inside a meeting
    assert resolve_kind(err, "active").kind is TrayKind.ERROR  # a problem always wins
    assert resolve_kind(ready, "idle").kind is TrayKind.READY


# ── snapshot ─────────────────────────────────────────────────────────────────
def _inputs(**kw):
    base = dict(
        state=TrayState(),
        last=LastDictation("Давай завтра зустрінемось", "Notes", 1_700_000_000.0, True),
        hotkey="Caps Lock",
        langs=[{"code": "uk", "label": "Українська", "key": "⌃⌥U", "on": True, "fav": True}],
        profiles={"items": [], "used": 0, "budget": 100, "over": False, "none": "-"},
        toggles={"enhance": False, "streaming": False, "save": False, "diarize": True, "meetMic": True},
        t={k[4:]: v for k, v in strings("uk").items() if k.startswith("pop.")},
        now=2000.0,
    )
    base.update(kw)
    return SnapshotInputs(**base)


ALL_STATES = [
    TrayState(k, c, tx)
    for k, c, tx in [
        (TrayKind.READY, "", ""),
        (TrayKind.RECORDING, "", ""),
        (TrayKind.RECOGNIZING, "", ""),
        (TrayKind.ENHANCING, "", ""),
        (TrayKind.BUFFERING, "", ""),
        (TrayKind.STARTING, "", ""),
        (TrayKind.COOLING, "", ""),
        (TrayKind.ERROR, ERR_WHISPER, ""),
        (TrayKind.ERROR, ERR_MIC, ""),
        (TrayKind.ERROR, ERR_SILENT, ""),
        (TrayKind.ERROR, ERR_OTHER, "Закоротко"),
    ]
]


@pytest.mark.parametrize("st", ALL_STATES, ids=lambda s: f"{s.kind.value}-{s.code}")
def test_snapshot_is_json_and_has_one_state(st):
    snap = build_snapshot(_inputs(state=st))
    json.dumps(snap)  # must serialise
    assert snap["state"]["kind"] == st.kind.value
    assert snap["state"]["dot"] == st.dot()


def test_snapshot_meeting_has_timer_and_no_invented_meters():
    snap = build_snapshot(_inputs(meeting_mode="active", meeting_elapsed=1513.7))
    assert snap["state"]["kind"] == "meeting"
    assert snap["state"]["elapsed"] == 1513
    assert snap["meeting"]["levels"] is None  # no data -> no meters


def test_snapshot_meeting_meters_pass_through_when_present():
    lv = {"sys": 0.7, "mic": 0.3}
    assert build_snapshot(_inputs(meeting_mode="active", meeting_elapsed=5, meeting_levels=lv))["meeting"]["levels"] == lv


def test_snapshot_recording_timer_from_since():
    snap = build_snapshot(_inputs(state=TrayState(TrayKind.RECORDING, since=1990.0)))
    assert snap["state"]["elapsed"] == 10


def test_snapshot_error_action_and_no_action_for_other():
    assert build_snapshot(_inputs(state=TrayState(TrayKind.ERROR, ERR_WHISPER)))["state"]["action"] == "start_whisper"
    assert build_snapshot(_inputs(state=TrayState(TrayKind.ERROR, ERR_MIC)))["state"]["action"] == "pick_mic"
    assert build_snapshot(_inputs(state=TrayState(TrayKind.ERROR, ERR_OTHER, "x")))["state"]["action"] == ""
    assert set(ERR_ACTION.values()) <= {"start_whisper", "pick_mic"}


def test_snapshot_last_and_empty_last():
    last = build_snapshot(_inputs())["last"]
    assert last["text"] == "Давай завтра зустрінемось" and last["app"] == "Notes" and last["inserted"] is True
    assert re.fullmatch(r"\d\d:\d\d", last["time"])
    assert build_snapshot(_inputs(last=None))["last"] is None
    # an unknown app name ("?") is hidden rather than shown
    assert build_snapshot(_inputs(last=LastDictation("a", "?", 1.0, False)))["last"]["app"] == ""


def test_snapshot_current_language():
    assert build_snapshot(_inputs())["lang"]["cur"]["code"] == "uk"


# ── page contract (html <-> handlers <-> i18n) ───────────────────────────────
def _html() -> str:
    return (SRC / "backend" / "tray_popover.html").read_text(encoding="utf-8")


def _handler_names() -> set[str]:
    tree = ast.parse((SRC / "backend" / "_macos.py").read_text(encoding="utf-8"))
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name == "_popover_handlers":
            ret = [n for n in ast.walk(fn) if isinstance(n, ast.Return)][-1]
            return {k.value for k in ret.value.keys}
    raise AssertionError("no _popover_handlers")


def test_every_page_action_has_a_handler():
    html = _html()
    sent = set(re.findall(r"send\('([a-z_]+)'", html))
    sent |= set(re.findall(r'data-a="([a-z_]+)"', html))  # the error button's dynamic action is checked via ERR_ACTION
    local = {"tgl_lang", "tgl_lang2", "tgl_prof", "tgl_mic"}  # handled inside the page
    handlers = _handler_names()
    assert (sent - local) <= handlers
    assert set(ERR_ACTION.values()) <= handlers
    assert {"set_toggle", "set_mic", "copy_last", "paste_again"} <= handlers


def test_every_page_string_exists_in_both_languages():
    html = _html()
    keys = set(re.findall(r"\bT\('([A-Za-z_.]+)'\)", html))
    keys |= {f"state.{k.value}" for k in TrayKind if k is not TrayKind.ERROR}
    keys |= {f"err.{c}" for c in (ERR_WHISPER, ERR_MIC, ERR_SILENT)}
    keys |= {f"sub.{c}" for c in (ERR_WHISPER, ERR_MIC, ERR_SILENT)}
    keys |= {f"act.{a}" for a in ERR_ACTION.values()}
    extra = {"quit", "settings", "editInSettings"}  # filled from tray.* in Tray._popover_state
    for lang in ("uk", "en"):
        have = {k[4:] for k in strings(lang) if k.startswith("pop.")} | extra
        assert keys - have == set(), (lang, keys - have)


def test_page_has_no_square_underlay():
    css = re.sub(r"/\*.*?\*/", "", _html().split("</style>")[0], flags=re.S)
    assert "backdrop-filter" not in css  # was the source of the visible rectangular corners
    assert re.search(r"html,body\{background:transparent\}", css)


def test_html_text_fills_flags(tmp_path):
    (tmp_path / "uk.png").write_bytes(b"\x89PNG")
    out = tray_popover.html_text(tmp_path)
    assert '"__FLAGS__"' not in out and "data:image/png;base64," in out


def test_popover_enabled_by_default_and_env_switch(monkeypatch):
    monkeypatch.delenv("PYSAR_TRAY_POPOVER", raising=False)
    assert tray_popover.enabled() is True
    monkeypatch.setenv("PYSAR_TRAY_POPOVER", "0")
    assert tray_popover.enabled() is False


def test_route_new_actions():
    seen = []
    h = {"paste_again": lambda: seen.append("p"), "set_toggle": lambda v: seen.append(v)}
    assert tray_popover.route('{"action":"paste_again"}', h)
    assert tray_popover.route('{"action":"set_toggle","value":{"key":"save","on":true}}', h)
    assert not tray_popover.route('{"action":"nope"}', h)
    assert seen == ["p", {"key": "save", "on": True}]
