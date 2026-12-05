"""Писар 05.12: голоси в Історії (сайдкар), show_history, компактна панель."""
import re
from pathlib import Path

from src.backend import settings_window as sw

MD = "# Зустріч\n\n**Голос 1 · 00:00:03**\nПривіт.\n\n**Невпізнаний · 00:00:09**\nХто це?\n\n**Голос 2 · 00:00:15**\nЯ.\n"


def _mk(tmp_path: Path):
    tr, rec = tmp_path / "tr", tmp_path / "rec"
    tr.mkdir(); rec.mkdir()
    (tr / "transcript_2026-12-04_15-10-00.md").write_text(MD, encoding="utf-8")
    return tr, rec


def test_sidecar_roundtrip_and_apply(tmp_path):
    tr, rec = _mk(tmp_path)
    md = next(tr.glob("*.md"))
    assert sw.load_voice_names(md) == {"names": {}, "turns": {}}
    sw.save_voice_names(md, {"names": {"Голос 1": "Оля"}, "turns": {"1": "Голос 2"}})
    assert sw.voices_sidecar(md).name.endswith(".голоси.json")
    side = sw.load_voice_names(md)
    from src import history as hj

    out = sw.apply_voice_names(hj.parse_turns(MD), side)
    assert out[0]["who"] == "Оля" and out[0]["raw"] == "Голос 1" and not out[0]["unk"]
    assert out[1]["who"] == "Голос 2" and not out[1]["unk"]  # призначено вручну
    sw.save_voice_names(md, {"names": {}, "turns": {}})
    assert not sw.voices_sidecar(md).exists()


def test_unrecognised_is_flagged_and_history_uses_names(tmp_path):
    tr, rec = _mk(tmp_path)
    jd = tmp_path / "j"; jd.mkdir()
    items, paths = sw.build_history(tr, rec, journal_dir=jd)
    h = items[0]
    assert [t["unk"] for t in h["turns"]] == [False, True, False]
    sw.save_voice_names(next(tr.glob("*.md")), {"names": {"Голос 1": "Оля"}, "turns": {}})
    items, _ = sw.build_history(tr, rec, journal_dir=jd)
    assert items[0]["turns"][0]["who"] == "Оля" and "Оля" in items[0]["voices"]
    assert not any(k.endswith(".json") for k in paths)  # сайдкар не плутається з транскриптом


def test_show_history_maps_path_to_id(tmp_path, monkeypatch):
    tr, rec = _mk(tmp_path)
    md = next(tr.glob("*.md"))
    monkeypatch.setattr(sw, "cached_history", lambda force=False: ([], {"m:" + md.name: md}))
    w = sw.SettingsWindow(lambda: {}, {})
    got = {}
    monkeypatch.setattr(w, "show", lambda screen=None, hist_id=None: got.update(screen=screen, hist_id=hist_id))
    w.show_history(str(md))
    assert got == {"screen": "hist", "hist_id": "m:" + md.name}
    w.show_history("/nonexistent.md")
    assert got["hist_id"] is None


def test_voice_handlers_write_sidecar(tmp_path, monkeypatch):
    tr, rec = _mk(tmp_path)
    md = next(tr.glob("*.md"))
    monkeypatch.setitem(sw._hist_cache, "paths", {"m:x": md})
    w = sw.SettingsWindow(lambda: {}, {})
    ex = w._extras
    ex.voice_rename({"id": "m:x", "raw": "Голос 1", "name": "Оля"})
    ex.voice_assign({"id": "m:x", "i": 1, "raw": "Голос 2"})
    assert sw.load_voice_names(md) == {"names": {"Голос 1": "Оля"}, "turns": {"1": "Голос 2"}}
    ex.voice_rename({"id": "m:x", "raw": "Голос 1", "name": ""})
    ex.voice_assign({"id": "m:x", "i": 1, "raw": ""})
    assert not sw.voices_sidecar(md).exists()


def test_html_has_compact_toggle_and_uk_keys():
    h = sw.build_html({"ui_lang": "uk", "t": {}})
    assert 'id="sb-tog"' in h and "sb.compact" in h and "selectHist" in h
    from src.i18n import strings

    uk, en = strings("uk"), strings("en")
    keys = set(re.findall(r'data-i18n(?:-ph)?="([\w.\-]+)"', h)) | set(re.findall(r'\bT\("([\w.\-]+)"', h))
    keys.discard("lang.")
    assert [k for k in keys if k not in uk] == []
    assert [k for k in keys if k not in en] == []
    assert not any(re.fullmatch(r"[a-z]+(\.[\w\-]+)+", uk[k]) for k in keys)  # жодного сирого ключа
