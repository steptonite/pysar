"""Wiring of the meeting island into VoiceTyper (04.12.2026): stop turns into the
«done» card instead of hide(), progress/voices/marks reach the window, levels reach
the tray. Mocks only — no AppKit window."""

import queue
import threading

from pysar.app import VoiceTyper
from tests.test_meeting_watchdog import _FakeRecorder, _vt  # noqa: F401


class _Island:
    def __init__(self, shown=True):
        self.shown = shown
        self.calls = []

    def is_shown(self):
        return self.shown

    def set_stopping(self, on):
        self.calls.append(("stopping", on))

    def hide(self):
        self.calls.append(("hide",))

    def finish(self, dur, voices, path):
        self.calls.append(("finish", dur, voices, path))

    def set_progress(self, done, total, unit="min"):
        self.calls.append(("progress", round(done, 2), round(total, 2), unit))

    def set_done_voices(self, voices, path=None):
        self.calls.append(("voices", voices, path))


def test_stop_finishes_the_island_instead_of_hiding():
    vt = _vt(since=1.0, started_ago=10.0)
    vt._sysrec = _FakeRecorder(since=1.0, secs=90.0)
    isl = _Island()
    vt._transcript_window = isl
    vt._stop_meeting()
    kinds = [c[0] for c in isl.calls]
    assert "finish" in kinds and "hide" not in kinds
    assert [c for c in isl.calls if c[0] == "finish"][0][1] == 90.0


def test_stop_with_hidden_island_just_resets_it():
    vt = _vt(since=1.0, started_ago=10.0)
    isl = _Island(shown=False)
    vt._transcript_window = isl
    vt._stop_meeting()
    assert ("stopping", False) in isl.calls and not [c for c in isl.calls if c[0] == "finish"]


def test_queued_minutes_sums_spans_and_skips_sentinel():
    q = queue.Queue()
    q.put((b"", "sys", (0.0, 60.0)))
    q.put((b"", "mic", (60.0, 150.0)))
    q.put(None)
    mins, n = VoiceTyper._queued_minutes(q)
    assert (round(mins, 2), n) == (2.5, 2)
    assert VoiceTyper._queued_minutes(None) == (0.0, 0)


def test_drain_reports_progress_in_minutes():
    vt = _vt(since=1.0, started_ago=10.0)
    isl = _Island()
    vt._transcript_window = isl
    vt._meeting_queue = queue.Queue()
    for i in range(3):
        vt._meeting_queue.put((b"", "sys", (i * 60.0, i * 60.0 + 60.0)))
    vt._meeting_queue.put(None)
    done = threading.Event()
    vt._meeting_worker = threading.Thread(target=lambda: done.wait(5), daemon=True)
    vt._meeting_worker.start()

    def eat():
        vt._meeting_queue.get()
        done.set()

    threading.Timer(0.6, eat).start()
    vt._await_drain()
    prog = [c for c in isl.calls if c[0] == "progress"]
    assert prog and prog[0][2] == 3.0 and prog[0][3] == "min"


def test_count_voices_counts_distinct_headings(tmp_path):
    f = tmp_path / "t.md"
    f.write_text(
        "# Pysar\n\n**Спікер 1 · 10:00:01**\n\nпривіт\n\n**Спікер 2 · 10:00:09**\n\nта\n\n"
        "**Спікер 1 · 10:00:20**\n\nще\n",
        encoding="utf-8",
    )
    assert VoiceTyper._count_voices(f) == 2
    assert VoiceTyper._count_voices(tmp_path / "nope.md") is None


def test_marks_file_written_next_to_the_transcript(tmp_path):
    vt = _vt(since=1.0, started_ago=10.0)
    md = tmp_path / "transcript_2026-12-04_10-00-00.md"
    md.write_text("x", encoding="utf-8")
    vt._last_transcript_path = str(md)
    vt._transcript_file = None
    vt._on_island_marks([{"clock": "10:00:05", "label": "Вони", "text": "важлива фраза"}])
    out = tmp_path / "transcript_2026-12-04_10-00-00.важливе.md"
    body = out.read_text(encoding="utf-8")
    assert "важлива фраза" in body and "10:00:05" in body


def test_status_provider_and_tray_levels():
    vt = _vt(since=1.0, started_ago=10.0)
    vt._sysrec = None
    assert vt._island_status() == (0.0, 0.0, None)

    class Rec(_FakeRecorder):
        def levels(self):
            return {"sys": 0.4, "mic": 0.1}

    vt._sysrec = Rec(since=1.0, mute=7.0)
    assert vt._island_status() == (0.4, 0.1, 7.0)
    vt._meeting = True
    assert vt._tray_levels() == {"sys": 0.4, "mic": 0.1}
    vt._meeting = False
    assert vt._tray_levels() is None
