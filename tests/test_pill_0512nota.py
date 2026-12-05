"""05.12.2026 нота автора: стоп з пігулки/меню, розгорнутий текст, «вставити ще раз»."""
from src.pill import (CLICKABLE_STATES, FULL_TEXT_H, LastText, PillState, pick_paste_target, pill_model,
                      scroll_offset)
from src.tray_state import (ERR_SILENT, ERR_OTHER, SnapshotInputs, TrayKind, TrayState, build_snapshot,
                            can_stop_dictation, state_from_pill)

from tests.test_pill import _typer


def _flat(m):
    return [e for r in m["rows"] for e in r]


def test_listening_is_clickable_and_esc_is_right_aligned_in_card():
    assert PillState.LISTENING in CLICKABLE_STATES
    m = pill_model(PillState.LISTENING, "uk", live="привіт світе")
    head = [e[0] for e in m["rows"][0]]
    assert head[-3:] == ["spacer", "expand", "esc"]  # esc glued to the right edge, not to the flag


def test_expand_shows_whole_text_in_scrollable_box():
    long = " ".join(f"слово{i}" for i in range(80))
    m = pill_model(PillState.LISTENING, "uk", live=long, expanded=True)
    body = m["rows"][1][0]
    assert body[0] == "full" and body[1].startswith("слово0") and body[1].endswith("слово79")
    assert body[2] == FULL_TEXT_H and m["width"] == 440.0
    assert pill_model(PillState.LISTENING, "uk", live=long)["rows"][1][0][0] == "live"
    assert ("expand", True) in m["rows"][0]


def test_no_expand_button_without_text():
    m = pill_model(PillState.LISTENING, "uk")
    assert m["layout"] == "pill" and not any(e[0] == "expand" for e in m["rows"][0])


def test_scroll_offset_clamps():
    assert scroll_offset(50, -30, 100) == 80
    assert scroll_offset(50, 80, 100) == 0
    assert scroll_offset(90, -50, 100) == 100
    assert scroll_offset(5, 3, 0) == 0


def test_stop_offered_only_while_take_is_open():
    rec = state_from_pill(PillState.LISTENING)
    assert can_stop_dictation(rec)
    assert can_stop_dictation(TrayState(TrayKind.ERROR, ERR_SILENT))
    assert not can_stop_dictation(TrayState(TrayKind.ERROR, ERR_OTHER))
    assert not can_stop_dictation(TrayState(TrayKind.READY))
    assert not can_stop_dictation(state_from_pill(PillState.RECOGNIZING))
    snap = build_snapshot(SnapshotInputs(state=rec))
    assert snap["state"]["canStop"] is True
    assert build_snapshot(SnapshotInputs(state=TrayState()))["state"]["canStop"] is False


def test_stop_action_stops_a_running_take(tmp_path):
    v = _typer(tmp_path)
    calls = []
    v._on_toggle = lambda: calls.append("toggle")
    v._on_pill_action("stop")
    assert calls == ["toggle"]
    v._recording = False
    v._on_pill_action("stop")  # nothing running: no second toggle
    assert calls == ["toggle"]


def test_cancel_action_is_esc(tmp_path):
    v = _typer(tmp_path)
    v._on_pill_action("cancel")
    assert v._recorder.cancelled == 1


def test_paste_target_returns_to_external_app_when_we_are_frontmost():
    cur = {"app": "pysar", "ax": None, "name": "Pysar"}
    back = {"app": "notes", "ax": 1, "name": "Notes"}
    assert pick_paste_target(cur, True, "notes", lambda a: back) is back
    assert pick_paste_target(cur, False, "notes", lambda a: back) is cur  # external app in front: as is
    assert pick_paste_target(cur, True, None, lambda a: back) is cur  # nothing remembered
    assert pick_paste_target(cur, True, "notes", lambda a: None) is cur  # remembered app gone
    def boom(a):
        raise RuntimeError
    assert pick_paste_target(cur, True, "notes", boom) is cur


def test_paste_last_uses_the_resolved_target(tmp_path):
    v = _typer(tmp_path)
    v._last.set("привіт", "Notes")
    got = []

    class P:
        def capture_target(self):
            return {"name": "Pysar"}

        def capture_paste_target(self):
            return {"name": "Notes"}

    v._paster = P()
    v._deliver = lambda text, target: got.append((text, target["name"]))
    v._on_paste_last()
    assert got == [("привіт", "Notes")]
