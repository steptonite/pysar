"""Журнал диктовок, голоси в транскрипті, «йде запис» — на ВИГАДАНИХ даних."""
import os
import time
from pathlib import Path

from src import history as hj
from src.backend import settings_window as sw


def test_journal_roundtrip_and_no_autoclean(tmp_path):
    hj.set_history_dir(tmp_path)
    try:
        t0 = time.time() - 40 * 86400  # стара диктовка теж лишається
        hj.record_dictation("Привіт, світе.", original="привіт світе", app="Notes", lang="uk",
                            profiles=["Суржик"], at=t0)
        hj.record_dictation("Друга.", app="Mail", lang="uk")
        hj.record_dictation("   ")  # порожнє не пишемо
        rows = hj.load_dictations()
        assert [r["text"] for r in rows] == ["Друга.", "Привіт, світе."]
        assert rows[1]["original"] == "привіт світе" and rows[1]["app"] == "Notes"
        assert rows[0]["original"] == ""  # без покращення оригінал не дублюємо
        assert hj.journal_stats() == (2, 2)
        # битий рядок не валить решту
        f = next(tmp_path.glob("*.jsonl"))
        with open(f, "a", encoding="utf-8") as fh:
            fh.write("{не json\n")
        assert len(hj.load_dictations()) == 2
    finally:
        hj.set_history_dir(None)


def test_parse_turns_voices_and_emoji_free():
    md = (
        "# Pysar transcript\n\n**Ви · 0:00:05**\n\nДобрий день.\n\n"
        "**Вони · Спікер 1 · 0:00:09**\n\nВітаю.\n\n**Вони · Спікер 2 · 0:00:20**\n\nТа й я.\n\n"
        "**❓ Невпізнаний · 0:00:30**\n\nшум\n"
    )
    t = hj.parse_turns(md)
    assert [x["who"] for x in t] == ["Ви", "Вони · Голос 1", "Вони · Голос 2", "Невідомий голос"]
    assert t[1]["text"] == "Вітаю." and t[1]["t"] == "0:00:09"
    assert hj.voices_of(t)[:2] == ["Ви", "Вони · Голос 1"]
    assert not any("❓" in x["who"] for x in t)


def test_is_live(tmp_path):
    hj.set_history_dir(tmp_path / "j")
    try:
        p = tmp_path / "transcript_2026-12-04_10-00-00.md"
        p.write_text("# x\n\n**10:00:01**\n\nтекст\n", encoding="utf-8")
        assert not hj.is_live(p)  # свіжий файл без маркера запису — НЕ «Йде запис»
        hj.mark_live(p)
        assert hj.is_live(p)
        hj.clear_live()
        assert not hj.is_live(p)
        hj.mark_live(p, pid=2**22 + 12345)  # мертвий процес
        assert not hj.is_live(p)
        hj.mark_live(p)
        hj.set_history_dir(tmp_path / "j")
        assert hj.clear_stale_live() == 0  # свій pid — не чіпає
        hj.mark_live(p, pid=2**22 + 12345)
        assert hj.clear_stale_live() == 1 and not hj.is_live(p)
    finally:
        hj.set_history_dir(None)


def test_fmt_clock():
    assert hj.fmt_clock("0:00:18") == "00:18" and hj.fmt_clock("1:02:03") == "1:02:03"
    assert hj.fmt_clock("00:09") == "00:09" and hj.fmt_clock("") == ""


def test_build_history_live_dictation_voices(tmp_path):
    tr, rec, jd = tmp_path / "t", tmp_path / "r", tmp_path / "j"
    for d in (tr, rec, jd):
        d.mkdir()
    (tr / "transcript_2026-12-04_10-00-00.md").write_text(
        "# T\n\n**Ви · 0:00:01**\n\nпривіт\n\n**Вони · Спікер 1 · 0:00:04**\n\nдобрий день\n\n_— ended 10:05 —_\n", encoding="utf-8")
    (tr / "transcript_2026-12-04_11-00-00.md").write_text("# T\n\n**11:00:02**\n\nзараз пишеться\n", encoding="utf-8")
    hj.set_history_dir(jd)
    try:
        now = time.time()
        hj.mark_live(tr / "transcript_2026-12-04_11-00-00.md")
        hj.record_dictation("Диктовка про щось.", original="диктовка", app="Notes", lang="uk", at=now)
        # WAV із парою в журналі не дублюється; WAV без пари лишається «тільки звук»
        (rec / "2026-12-04_09-00-00.wav").write_bytes(b"")
        items, paths = sw.build_history(tr, rec, journal_dir=jd)
    finally:
        hj.set_history_dir(None)
    kinds = [(h["kind"], bool(h.get("live"))) for h in items]
    assert kinds[0] == ("meet", True)  # «Йде запис» — першим рядком
    d = next(h for h in items if h["kind"] == "dict" and h.get("text"))
    assert d["orig"] == "диктовка" and d["app"] == "Notes" and d["can_paste"]
    m = next(h for h in items if h["kind"] == "meet" and not h["live"])
    assert m["voices"] == ["Ви", "Вони · Голос 1"] and len(m["turns"]) == 2
    assert any(h["kind"] == "dict" and not h.get("text") for h in items)  # старий WAV
