"""Журнал диктовок і розбір транскриптів для вікна «Історія».

Диктовка раніше існувала тільки як WAV (текст не зберігався ніде, крім
«останньої диктовки» в last_text.json). Тепер кожна диктовка пишеться рядком
JSON у `<дані>/history/РРРР-ММ-ДД.jsonl`. Нічого не чиститься автоматично:
журнал росте, поки автор сам не видалить файл. Чистий файловий ввід-вивід,
без AppKit — тестується без вікна.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from .paths import data_dir

_LOCK = threading.Lock()
_override: Path | None = None  # лише для тестів


def history_dir() -> Path:
    d = _override or (data_dir() / "history")
    d.mkdir(parents=True, exist_ok=True)
    return d


def set_history_dir(path: Path | None) -> None:
    global _override
    _override = Path(path) if path else None


def record_dictation(
    text: str,
    *,
    original: str = "",
    app: str = "?",
    lang: str = "",
    profiles: list[str] | None = None,
    inserted: bool = True,
    mode: str = "batch",
    at: float | None = None,
) -> dict | None:
    """Дописати диктовку в журнал дня. Ніколи не кидає: збій журналу не має
    ламати диктовку. Порожній текст не пишемо."""
    text = (text or "").strip()
    if not text:
        return None
    ts = at or time.time()
    original = (original or "").strip()
    row = {
        "id": f"{int(ts * 1000)}",
        "at": datetime.fromtimestamp(ts).isoformat(timespec="seconds"),
        "ts": ts,
        "text": text,
        "original": original if original and original != text else "",
        "app": app or "?",
        "lang": lang or "",
        "profiles": list(profiles or []),
        "inserted": bool(inserted),
        "mode": mode,
    }
    try:
        path = history_dir() / (datetime.fromtimestamp(ts).strftime("%Y-%m-%d") + ".jsonl")
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with _LOCK:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)
        return row
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ history journal failed: {e}")
        return None


def load_dictations(limit: int = 200, directory: Path | None = None) -> list[dict]:
    """Найновіші диктовки першими. Битий рядок пропускається, не валить решту."""
    d = directory or history_dir()
    rows: list[dict] = []
    with contextlib.suppress(Exception):
        for f in sorted(d.glob("*.jsonl"), reverse=True):
            day: list[dict] = []
            with contextlib.suppress(Exception), open(f, encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    with contextlib.suppress(Exception):
                        r = json.loads(ln)
                        if isinstance(r, dict) and r.get("text"):
                            day.append(r)
            rows.extend(reversed(day))
            if len(rows) >= limit:
                break
    return rows[:limit]


def journal_stats(directory: Path | None = None) -> tuple[int, int]:
    """(кількість диктовок, кількість днів) у журналі — для рядка «Зберігається»."""
    d = directory or history_dir()
    n = days = 0
    with contextlib.suppress(Exception):
        for f in d.glob("*.jsonl"):
            days += 1
            with contextlib.suppress(Exception), open(f, encoding="utf-8", errors="replace") as fh:
                n += sum(1 for ln in fh if ln.strip())
    return n, days


# ── Транскрипт зустрічі → репліки по голосах ─────────────────────────────────
_HEAD = re.compile(r"^\*\*(?P<who>.+?)\s·\s(?P<t>[0-9:\-]+)\*\*\s*$")
_BARE = re.compile(r"^\*\*(?P<t>\d{1,2}:\d{2}(?::\d{2})?)\*\*\s*$")
_EMOJI = re.compile("[☀-➿\U0001f000-\U0001faff️]")


def _who_label(raw: str) -> str:
    """«Спікер 2» → «Голос 2»; емодзі та «Невпізнаний» → без значків."""
    s = _EMOJI.sub("", raw).strip()
    if not s or s.lower().startswith("невпізнан"):
        return "Невідомий голос"
    return re.sub(r"\bСпікер\b", "Голос", s)


def parse_turns(md: str, max_turns: int = 400) -> list[dict]:
    """Репліки з .md: [{who, t, text}]. Формат: `**Хто · HH:MM:SS**` + абзац.
    Блок без імені (`**HH:MM:SS**`, режим «змішано») отримує who=""."""
    turns: list[dict] = []
    cur: dict | None = None
    for ln in md.splitlines():
        s = ln.strip()
        if not s or s.startswith("# ") or s.startswith("_—"):
            continue
        m = _HEAD.match(s)
        b = None if m else _BARE.match(s)
        if m or b:
            if cur and cur["text"]:
                turns.append(cur)
            cur = {
                "who": _who_label(m.group("who")) if m else "",
                "t": (m or b).group("t"),
                "text": "",
            }
            if len(turns) >= max_turns:
                cur = None
                break
            continue
        if cur is None:
            cur = {"who": "", "t": "", "text": ""}
        cur["text"] = (cur["text"] + " " + s).strip()
    if cur and cur["text"] and len(turns) < max_turns:
        turns.append(cur)
    return turns


def fmt_clock(t: str) -> str:
    """«0:00:18» → «00:18», «1:02:03» → «1:02:03», «00:09» без змін: той самий вигляд,
    що в живому острові (раніше `[:5]` різало «0:00:18» до «0:00:»)."""
    parts = [p for p in (t or "").strip().split(":") if p != ""]
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return (t or "")[:8]
    if len(nums) == 3:
        h, m, sec = nums
        return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"
    if len(nums) == 2:
        return f"{nums[0]:02d}:{nums[1]:02d}"
    return (t or "")[:8]


def voices_of(turns: list[dict]) -> list[str]:
    out: list[str] = []
    for t in turns:
        if t["who"] and t["who"] not in out:
            out.append(t["who"])
    return out


def _live_dir() -> Path:
    d = history_dir() / ".live"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # PermissionError: процес є
    return True


def mark_live(md_path: Path, pid: int | None = None) -> None:
    """Запис справді йде: маркер `.live/<файл>` з pid Писаря. Знімається на стоп
    (`clear_live`) і при старті Писаря (`clear_stale_live`). Ніколи не кидає."""
    with contextlib.suppress(Exception):
        (_live_dir() / Path(md_path).name).write_text(str(pid or os.getpid()), encoding="utf-8")


def clear_live(md_path: Path | None = None) -> None:
    """Зняти маркер одного файла (або всі маркери цього процесу)."""
    with contextlib.suppress(Exception):
        if md_path is not None:
            (_live_dir() / Path(md_path).name).unlink(missing_ok=True)
            return
        me = str(os.getpid())
        for f in _live_dir().iterdir():
            with contextlib.suppress(Exception):
                if f.read_text(encoding="utf-8").strip() == me:
                    f.unlink()


def clear_stale_live() -> int:
    """Старт Писаря: маркери мертвих процесів (аварія, перезапуск) — геть."""
    n = 0
    with contextlib.suppress(Exception):
        for f in _live_dir().iterdir():
            with contextlib.suppress(Exception):
                txt = f.read_text(encoding="utf-8").strip()
                if not txt.isdigit() or not _pid_alive(int(txt)) or int(txt) != os.getpid():
                    f.unlink()
                    n += 1
    return n


def is_live(md_path: Path, now: float | None = None, fresh_sec: float = 150.0) -> bool:
    """Транскрипт ще пишеться — лише за маркером запису (джерело правди — стан
    застосунку), не за виглядом файлу: 05.12.2026 завершена зустріч висіла «Йде
    запис», бо файл був свіжий. Маркер без живого процесу не рахується."""
    try:
        mk = _live_dir() / Path(md_path).name
        txt = mk.read_text(encoding="utf-8").strip()
        return txt.isdigit() and _pid_alive(int(txt))
    except OSError:
        return False


def retention_summary(keep_last: int, meeting_keep: int, save_recordings: bool) -> dict:
    """Що зберігається, а що чиститься — одним словником для рядка в Історії."""
    return {
        "dictation_text": "завжди",  # журнал history/*.jsonl, без автоочистки
        "transcripts": "завжди",  # *.md не чіпає жодна автоочистка
        "dictation_audio": int(keep_last) if save_recordings else 0,
        "meeting_audio": int(meeting_keep),  # 0 = усе
    }
