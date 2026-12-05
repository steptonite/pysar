"""Єдина дизайн-логіка вікна (05.12): значки лише svg, один радіус/висота кнопок,
один блок підказок для зустрічей і файлів."""
import re

from src.backend.settings_window import build_html
from src.i18n import strings
from tests.test_settings_window import _state


def _html():
    return build_html(_state())


def test_no_text_glyph_icons_in_ui_code():
    html = _html()
    for glyph in ('"✕"', "'✕'", '"×"', '"☆"', '"★"', '"⋯"', '"‹ "', "content:\"›\"", '"−"', 'el("button", null, "+")'):
        assert glyph not in html, glyph


def test_buttons_share_one_height_and_radius():
    html = _html()
    m = re.search(r"button\.primary,button\.ghost,button\.danger[^{]*\{([^}]*)\}", html)
    assert m, "нема єдиного правила кнопок"
    rule = m.group(1)
    assert "height:28px" in rule and "border-radius:7px" in rule
    assert ".iconbtn{height:26px" not in html
    assert ".pc-foot button{height:30px" not in html


def test_one_hint_block_for_meetings_and_files():
    html = _html()
    for cid in ("hint-src", "hint-text", "hint-bank", "hint-saveas", "hint-del", "hint-save"):
        assert f'id="{cid}"' in html
    for old in ("mt-prompt-src", "ft-prompt-src", 'id="mt-prompt"', 'id="ft-prompt"', "mt-pbank", "ft-pbank", 'id="ft-need"'):
        assert old not in html, old


def test_hint_block_writes_both_legacy_key_sets():
    html = _html()
    for act in ("set_meeting_prompt", "set_ft_prompt", "set_meeting_prompt_source", "set_ft_prompt_source"):
        assert f'send("{act}"' in html
    # міграція: старі ключі читаються
    assert "STATE.meeting_prompt" in html and "STATE.ft_prompt" in html
    # порожній власний опис не блокує вибір файлів (ft-source=custom лише з текстом)
    assert 'eff ? "custom" : "auto"' in html


def test_hint_strings_have_no_jargon_and_both_languages():
    jargon = re.compile(r"промт|пресет|кастомн|prompt|preset|custom", re.I)
    for lang in ("uk", "en"):
        t = strings(lang)
        keys = [k for k in t if k.startswith("hint.")]
        assert len(keys) >= 15
        for k in keys:
            assert not jargon.search(t[k]), (lang, k, t[k])
