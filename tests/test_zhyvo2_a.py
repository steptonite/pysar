import re

from src import i18n
from src.i18n import strip_emoji, t
from src.tray_state import SnapshotInputs, TrayState, build_snapshot, kind_from_legacy, TrayKind

EMO = re.compile("[\U0001F000-\U0001FAFF☀-✒✕-➿⭐⏳⌛‼️]")


def test_strip_cases():
    assert strip_emoji("🗣 Розділяю спікерів… (мак зайнятий)") == "Розділяю спікерів… (мак зайнятий)"
    assert strip_emoji("Покращую… ✨") == "Покращую…"
    assert strip_emoji("  ⚠️ понад бюджет").strip() == "понад бюджет"
    assert strip_emoji("✓ → {app}: ⌘V") == "✓ → {app}: ⌘V"
    assert strip_emoji("‼️ Звуку не було") == "Звуку не було"


def test_no_emoji_in_visible_strings():
    for lang in ("uk", "en"):
        for k, v in i18n.strings(lang).items():
            if k.startswith("st."):
                continue
            assert not EMO.search(v), (lang, k, v)
    assert not EMO.search(t("uk", "tray.settings"))


def test_legacy_status_mapping_survives():
    assert kind_from_legacy("", i18n._UK["st.diarCooling"].format(t=70)).kind is TrayKind.COOLING
    assert kind_from_legacy("", i18n._UK["st.diarRunning"]).kind is TrayKind.RECOGNIZING


def test_island_flag_in_snapshot():
    s = build_snapshot(SnapshotInputs(state=TrayState(TrayKind.MEETING), meeting_mode="active", meeting_hidden=True))
    assert s["meeting"]["hidden"] is True
    assert t("uk", "pop.islandShow") and t("en", "pop.islandHide")
