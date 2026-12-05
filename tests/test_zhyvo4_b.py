"""Коло 4, агент B: вікно налаштувань (профілі-полотно, чипи голосів, розмір, тексти)."""
from src.backend import settings_window as sw
from src.i18n import strings


def test_short_time_like_island():
    assert sw._short_t("0:00:09") == "00:09"
    assert sw._short_t("0:12:30") == "12:30"
    assert sw._short_t("1:02:03") == "1:02:03"
    assert sw._short_t("") == ""


def test_real_voices_exclude_they_and_unknown():
    turns = [
        {"who": "Вони", "raw": "Вони", "unk": False},
        {"who": "Невідомий голос", "raw": "Невідомий голос", "unk": True},
        {"who": "Оля", "raw": "Голос 1", "unk": False},
        {"who": "Оля", "raw": "Голос 1", "unk": False},
        {"who": "Голос 2", "raw": "Голос 2", "unk": False},
    ]
    assert sw.real_voices(turns) == ["Оля", "Голос 2"]
    assert sw.real_voices([{"who": "Вони", "raw": "Вони", "unk": False}]) == []


def test_window_default_size_not_compressed():
    assert sw.SettingsWindow._WIDTH >= 1100 and sw.SettingsWindow._HEIGHT >= 760
    assert sw.SettingsWindow._MIN_W < sw.SettingsWindow._WIDTH


def test_compact_sidebar_clears_traffic_lights():
    import re
    m = re.search(r"\.sb\.compact\{width:(\d+)px", sw._TEMPLATE)
    assert m and int(m.group(1)) >= 72


def test_profile_editor_is_separate_canvas_with_collapsed_more():
    # 05.12.2026 автор: усі профілі — однією підсторінкою (#profpage), редагування
    # розгортає рядок на місці; додаткове — під згорнутим «Ще» (pc-adv).
    t = sw._TEMPLATE
    assert 'id="profpage"' in t and "pc-adv" in t
    assert "adv.open = true" in t  # відкривається лише коли там вже є дані
    assert "Auto (general)" not in t


def test_voice_model_text_plain_no_emoji():
    for lang in ("uk", "en"):
        s = strings(lang)
        for k in ("diar.ready", "diar.need", "v4.models"):
            assert "✅" not in s[k]
        assert "інтернет" in strings("uk")["diar.ready"]
