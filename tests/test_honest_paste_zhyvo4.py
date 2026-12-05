"""05.12.2026: Finder / стіл / вікно Писаря не вставляють — картка, не «Вставлено»."""
from __future__ import annotations

import types

from pysar.pill import PillState, classify_focus
from tests.test_pill import _typer


def test_classify_focus_matrix():
    # текстове поле
    assert classify_focus("com.apple.Notes", False, "AXTextArea", False) == "text"
    assert classify_focus("com.apple.finder", False, "AXTextField", True) == "text"  # перейменування
    # Finder: список/стіл/нічого — не поле
    assert classify_focus("com.apple.finder", False, "AXScrollArea", False) == "not_text"
    assert classify_focus("com.apple.finder", False, None, False) == "not_text"
    # власне вікно Писаря — завжди не поле
    assert classify_focus("com.pysar", True, "AXTextField", True) == "not_text"
    # решта застосунків: явно не-текстова роль → картка; нечитабельне → як раніше
    assert classify_focus("com.google.Chrome", False, "AXList", False) == "not_text"
    assert classify_focus("com.todesktop.x", False, "AXWebArea", False) == "unknown"
    assert classify_focus("com.x", False, None, False) == "unknown"


class _Paster:
    def __init__(self, verdict, has_edit=True):
        self.verdict, self.has_edit, self.pasted, self.clip = verdict, has_edit, [], None

    def classify_focus(self, target):
        return self.verdict

    def has_editable_focus(self, target=None):
        return self.has_edit

    def paste_text(self, text, target):
        self.pasted.append(text)
        return True

    def set_clipboard(self, text):
        self.clip = text


def _deliver(tmp_path, verdict, target):
    v = _typer(tmp_path)
    v._paster = _Paster(verdict)
    v._pill_hide_later = lambda *a, **k: None
    v._onboarding_take = lambda t: False
    v._tray.disarm_escape = lambda: None
    ok = v._deliver("Вигаданий текст.", target)
    return v, ok


def test_finder_with_ax_element_shows_card_not_inserted(tmp_path):
    v, ok = _deliver(tmp_path, "not_text", {"name": "Finder", "ax": object(), "app": object()})
    assert ok is False and v._paster.pasted == []
    assert v._tray.pills[-1][0] is PillState.TEXTCARD
    assert v._paster.clip == "Вигаданий текст." and v._last.get().inserted is False


def test_own_window_shows_card(tmp_path):
    v, ok = _deliver(tmp_path, "not_text", {"name": "Pysar", "ax": None, "app": object()})
    assert ok is False and v._tray.pills[-1][0] is PillState.TEXTCARD


def test_text_field_pastes_and_says_inserted(tmp_path):
    v, ok = _deliver(tmp_path, "text", {"name": "Notes", "ax": object(), "app": object()})
    assert ok is True and v._paster.pasted == ["Вигаданий текст."]
    assert v._tray.pills[-1][0] is PillState.INSERTED


def test_unknown_with_ax_still_pastes(tmp_path):  # Electron: не хибити (правило 07.08)
    v, ok = _deliver(tmp_path, "unknown", {"name": "Claude", "ax": object(), "app": object()})
    assert ok is True and v._tray.pills[-1][0] is PillState.INSERTED


def test_judge_paste_unchanged_value_is_failed():
    from pysar.pill import judge_paste

    assert judge_paste("abc", "abc", "Вигаданий текст") == "failed"
