"""Native Settings window — an NSWindow hosting a WKWebView (v4, 04.12.2026).

Layout: a sidebar (History · Dictation · Meetings & files · System) over one
styled HTML document, plus a 3-step onboarding overlay. Every control keeps the
element id and the handler name it had in the old drill-in screens, so the
back-end handlers in ``_macos.py`` are untouched; the new bits (history list,
macOS permission status, onboarding flag, "clear older", "show log") live in
the ``_Extras`` layer below, which ``SettingsWindow`` merges in on its own.

This module is split so the logic is testable without AppKit:
  • build_html(state)        — pure: renders the document from a state dict
  • dispatch(msg, handlers)  — pure: routes a JS→Python message to a handler
  • build_history / permissions_state / clear_older — plain functions, tested
                               against temp dirs (never the real user data)
  • SettingsWindow           — thin glue (NSWindow + WKWebView + bridge), only
                               touched at runtime, never in tests

After the first paint the window is never reloaded: state changes are pushed in
with evaluateJavaScript(window.pysarApply(...)), so the user keeps their place
across an edit/delete/import.

The heavy AppKit/WebKit imports are lazy (inside SettingsWindow) so importing
this module — e.g. from the test suite — needs nothing but the stdlib.
"""

import base64
import contextlib
import json
import re
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

# ── Pure core (testable) ─────────────────────────────────────────────────────


def dispatch(msg: dict, handlers: dict[str, Callable]) -> None:
    """Route one decoded JS message to its handler.

    A message is ``{"action": <name>}`` with an optional ``"value"``. Handlers
    that carry a value (toggles, selects) are called with it; valueless ones
    (a button press) are called with no args. Unknown actions are ignored, so a
    stale front-end can never crash the back-end.
    """
    action = msg.get("action")
    handler = handlers.get(action)
    if handler is None:
        return
    if "value" in msg:
        handler(msg["value"])
    else:
        handler()


_FLAGS_DIR = Path(__file__).resolve().parent / "flags"
_flag_cache: dict | None = None


def _flag_uris() -> dict:
    """Colour flag chips (backend/flags/*.png) as data: URIs, loaded once. The
    page is loaded with no base URL, so file: sources would not resolve."""
    global _flag_cache
    if _flag_cache is None:
        out = {}
        with contextlib.suppress(Exception):
            for p in sorted(_FLAGS_DIR.glob("*.png")):
                out[p.stem] = "data:image/png;base64," + base64.b64encode(p.read_bytes()).decode()
        _flag_cache = out
    return _flag_cache


def build_html(state: dict) -> str:
    """Render the settings document. ``state`` carries the general settings plus
    the profile library (profiles, active_profiles, current_lang, token_budget).
    """
    return _TEMPLATE.replace("/*__FLAGS__*/{}", json.dumps(_flag_uris())).replace(
        "/*__STATE__*/null", _encode(state)
    )


def _encode(state: dict) -> str:
    """JSON for embedding inside a <script>. Escapes "<" so the payload can't
    break out of the tag (covers "</script>" and the U+2028/2029 edge cases)."""
    return json.dumps(state, ensure_ascii=False).replace("<", "\\u003c")


# ── v4 extras: history, permissions, onboarding flag, cleanup ────────────────
# Kept free of AppKit at import time; every OS touch is lazy and wrapped, so a
# missing framework degrades to "unknown", never to a broken window.

_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})")
_PREVIEW_CHARS = 1500
_MD_READ_MAX = 400_000
_HISTORY_LIMIT = 80
_TURNS_FOR_NEWEST = 15  # реплік по голосах шлемо лише для найновіших карток


def is_live_or_recent_slot(n_done: int) -> bool:
    return n_done < _TURNS_FOR_NEWEST
_hist_cache: dict = {"t": 0.0, "items": [], "paths": {}, "key": None}


def _clean_md(raw: str) -> str:
    """A transcript .md as plain reading text: drop the title line and the
    **speaker · HH:MM:SS** stamps, keep the spoken lines."""
    lines = []
    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.startswith("# ") or s.startswith("_—"):
            continue
        if s.startswith("**") and s.endswith("**"):
            continue
        lines.append(s)
    return "\n\n".join(lines)


def _parse_stamp(name: str, fallback: float) -> datetime:
    m = _TS_RE.search(name)
    if m:
        with contextlib.suppress(ValueError):
            return datetime.strptime(f"{m.group(1)} {m.group(2)}:{m.group(3)}:{m.group(4)}", "%Y-%m-%d %H:%M:%S")
    return datetime.fromtimestamp(fallback)


def _wav_seconds(p: Path) -> int:
    import wave

    with contextlib.suppress(Exception), wave.open(str(p), "rb") as wf:
        return int(wf.getnframes() / float(wf.getframerate() or 1))
    return 0


def _load_journal(journal_dir: Path | None = None) -> list[dict]:
    from .. import history as hj

    with contextlib.suppress(Exception):
        return hj.load_dictations(limit=_HISTORY_LIMIT * 2, directory=journal_dir)
    return []


def voices_sidecar(md: Path) -> Path:
    """`<транскрипт>.голоси.json`: імена голосів і ручні призначення реплік."""
    return md.with_suffix(".голоси.json")


def load_voice_names(md: Path) -> dict:
    """{"names": {"Голос 1": "Оля"}, "turns": {"3": "Голос 2"}} (порожнє, якщо файлу нема)."""
    out = {"names": {}, "turns": {}}
    with contextlib.suppress(Exception):
        raw = json.loads(voices_sidecar(md).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in ("names", "turns"):
                v = raw.get(k)
                if isinstance(v, dict):
                    out[k] = {str(a)[:80]: str(b)[:80] for a, b in v.items()}
    return out


def save_voice_names(md: Path, data: dict) -> None:
    sc = voices_sidecar(md)
    clean = {k: {a: b for a, b in (data.get(k) or {}).items() if b} for k in ("names", "turns")}
    if not clean["names"] and not clean["turns"]:
        with contextlib.suppress(OSError):
            sc.unlink()
        return
    tmp = sc.with_name(sc.name + ".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(sc)


_NOT_VOICES = {"", "Вони", "Невідомий голос"}


def _short_t(t) -> str:
    """«0:00:09» -> «00:09» (як в острові); година лишається, якщо вона є."""
    s = str(t or "")
    parts = s.split(":")
    if len(parts) == 3 and parts[0].isdigit() and int(parts[0]) == 0:
        return f"{parts[1].zfill(2)}:{parts[2].zfill(2)}"
    return s


def real_voices(turns: list[dict]) -> list[str]:
    """Справжні голоси зустрічі (ім'я для показу), без «Вони» і «Невідомий голос»."""
    out: list[str] = []
    for t in turns:
        if t.get("unk") or t.get("raw") in _NOT_VOICES:
            continue
        w = t.get("who") or ""
        if w and w not in out:
            out.append(w)
    return out


def apply_voice_names(turns: list[dict], side: dict) -> list[dict]:
    """Репліки з ім'ям для показу: `raw` — оригінальна мітка (ключ для
    перейменування), `who` — що бачить людина, `unk` — голос не розпізнано."""
    names, per = side.get("names") or {}, side.get("turns") or {}
    out = []
    for i, t in enumerate(turns):
        raw = t["who"]
        unk = raw in ("", "Невідомий голос")
        if str(i) in per:
            raw, unk = per[str(i)], False
        out.append({**t, "i": i, "raw": raw, "who": names.get(raw, raw), "unk": unk})
    return out


def build_history(
    transcripts: Path | None = None,
    recordings: Path | None = None,
    limit: int = _HISTORY_LIMIT,
    journal_dir: Path | None = None,
) -> tuple[list[dict], dict[str, Path]]:
    """Recent dictations and meetings/files from what is already on disk.

    Dictations exist only as saved WAVs (the app keeps no dictation text), so
    they list as time + length. Meetings and files come from the transcript
    .md files, with a short preview for reading and search. Returns
    (items newest-first, id → path) — the id map is how open/copy/reveal find
    the file again without trusting a path coming back from the page.
    """
    if transcripts is None or recordings is None:
        from .. import recordings as rec
        from .. import transcripts as tr

        transcripts = transcripts or tr.transcripts_dir()
        recordings = recordings or rec.recordings_dir()
    items: list[dict] = []
    paths: dict[str, Path] = {}

    # Диктовки: журнал history/*.jsonl (текст + оригінал + застосунок). WAV
    # без пари в журналі (старі записи) лишаються рядками «тільки звук».
    journal = _load_journal(journal_dir)
    jts = sorted(float(r.get("ts") or 0) for r in journal)
    for r in journal:
        when = datetime.fromtimestamp(float(r.get("ts") or 0))
        hid = "j:" + str(r.get("id"))
        full = str(r.get("text") or "")
        items.append(
            {
                "id": hid, "kind": "dict", "title": "", "text": full[:6000],
                "orig": str(r.get("original") or "")[:6000],
                "app": str(r.get("app") or ""), "lang": str(r.get("lang") or ""),
                "profiles": list(r.get("profiles") or []),
                "day": when.strftime("%Y-%m-%d"), "time": when.strftime("%H:%M"),
                "dur": 0, "words": len(full.split()), "can_text": False, "can_paste": True,
                "_ts": when.timestamp(),
            }
        )
        _hist_cache.setdefault("rec", {})[hid] = full
    with contextlib.suppress(Exception):
        for p in recordings.glob("*.wav"):
            st = p.stat()
            when = _parse_stamp(p.name, st.st_mtime)
            w0 = when.timestamp()
            if any(w0 - 5 <= t <= w0 + 240 for t in jts):
                continue  # цю диктовку вже показує журнал
            hid = "d:" + p.name
            items.append(
                {
                    "id": hid, "kind": "dict", "title": "", "text": "",
                    "day": when.strftime("%Y-%m-%d"), "time": when.strftime("%H:%M"),
                    "dur": _wav_seconds(p), "words": 0, "can_text": False,
                    "_ts": w0,
                }
            )
            paths[hid] = p
    from .. import history as hj

    turns_done: list[int] = []
    with contextlib.suppress(Exception):
        for p in sorted(transcripts.glob("*.md"), key=lambda q: q.stat().st_mtime, reverse=True):
            name = p.name
            is_file = name.startswith("file_")
            if not (name.startswith("transcript_") or is_file) or name.endswith(".спікери.md"):
                continue
            st = p.stat()
            when = _parse_stamp(name, st.st_mtime)
            try:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    body = _clean_md(fh.read(_MD_READ_MAX))
            except OSError:
                body = ""
            title = ""
            if is_file:
                stem = name[len("file_"):-3]
                m = _TS_RE.search(stem)
                title = (stem[: m.start()].rstrip("_") if m else stem) or stem
            hid = ("f:" if is_file else "m:") + name
            live = (not is_file) and hj.is_live(p)
            turns, voices = [], []
            if len(items) < 400:
                with contextlib.suppress(Exception), open(p, encoding="utf-8", errors="replace") as fh:
                    allt = hj.parse_turns(fh.read(_MD_READ_MAX))
                if allt:
                    allt = apply_voice_names(allt, load_voice_names(p))
                voices = real_voices(allt) if allt else []
                if is_live_or_recent_slot(len(turns_done)):
                    turns = [
                        {k: t[k] for k in ("who", "t", "i", "raw", "unk")} | {"text": t["text"][:420], "t": _short_t(t.get("t"))}
                        for t in allt[-40 if live else None:][:40]
                    ]
                turns_done.append(1)
            items.append(
                {
                    "id": hid, "kind": "file" if is_file else "meet", "title": title,
                    "text": body[:_PREVIEW_CHARS],
                    "day": when.strftime("%Y-%m-%d"), "time": when.strftime("%H:%M"),
                    "dur": 0, "words": len(body.split()), "can_text": True,
                    "live": live, "turns": turns, "voices": voices,
                    "_ts": when.timestamp(),
                }
            )
            paths[hid] = p
    items.sort(key=lambda h: (bool(h.get("live")), h["_ts"]), reverse=True)
    items = items[:limit]
    keep = {h["id"] for h in items}
    for h in items:
        h.pop("_ts", None)
    return items, {k: v for k, v in paths.items() if k in keep}


def cached_history(force: bool = False) -> tuple[list[dict], dict[str, Path]]:
    """build_history() with a short TTL: state is pushed every second while a
    file queue runs, and the folder scan should not run that often."""
    now = time.monotonic()
    ttl = 1.0 if any(h.get("live") for h in _hist_cache["items"]) else 4.0
    if force or now - _hist_cache["t"] > ttl:
        items, paths = build_history()
        _hist_cache.update(t=now, items=items, paths=paths)
    return _hist_cache["items"], _hist_cache["paths"]


def permissions_state() -> dict:
    """macOS permission status for the three rows in System/onboarding. Status
    only — nothing here shows a system prompt. True / False; a probe that fails
    reads False (the row then offers the button, the safe side)."""
    out = {"mic": False, "kbd": False, "screen": False}
    with contextlib.suppress(Exception):
        from AVFoundation import AVCaptureDevice

        out["mic"] = int(AVCaptureDevice.authorizationStatusForMediaType_("soun")) == 3
    with contextlib.suppress(Exception):
        from . import _permissions

        out["kbd"] = (
            _permissions.input_monitoring_status() == _permissions.GRANTED
            and _permissions.ensure_accessibility(prompt=False)
        )
    with contextlib.suppress(Exception):
        import Quartz

        out["screen"] = bool(Quartz.CGPreflightScreenCaptureAccess())
    return out


_PANES = {
    "mic": "Privacy_Microphone",
    "kbd": "Privacy_ListenEvent",
    "screen": "Privacy_ScreenCapture",
}


def _open(args: list[str]) -> None:
    with contextlib.suppress(Exception):
        subprocess.Popen(["open", *args])  # noqa: S603,S607 — fixed argv, no shell


def request_permission(kind: str) -> None:
    """Ask for one permission: the system prompt where macOS has one and the
    answer is still open, otherwise the matching System Settings pane."""
    if kind not in _PANES:
        return
    prompted = False
    with contextlib.suppress(Exception):
        if kind == "mic":
            from AVFoundation import AVCaptureDevice

            if int(AVCaptureDevice.authorizationStatusForMediaType_("soun")) == 0:
                AVCaptureDevice.requestAccessForMediaType_completionHandler_("soun", lambda ok: None)
                prompted = True
        elif kind == "kbd":
            from . import _permissions

            _permissions.request_input_monitoring()
            _permissions.ensure_accessibility(prompt=True)
        elif kind == "screen":
            import Quartz

            Quartz.CGRequestScreenCaptureAccess()
    if not prompted:
        _open([f"x-apple.systempreferences:com.apple.preference.security?{_PANES[kind]}"])


def _onboarding_file() -> Path:
    from ..paths import data_dir

    return data_dir() / "onboarding.json"


def _prefs_file() -> Path:
    from ..paths import data_dir

    return data_dir() / "window_prefs.json"


def window_prefs() -> dict:
    """Дрібні налаштування вигляду вікна (компактна панель). Власний файл."""
    try:
        d = json.loads(_prefs_file().read_text())
        return {"sb_compact": bool(d.get("sb_compact"))}
    except Exception:
        return {"sb_compact": False}


def save_window_prefs(**kw) -> None:
    try:
        f = _prefs_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({**window_prefs(), **kw}))
    except Exception as e:
        print(f"⚠️ could not save window prefs: {e}")


def onboarding_flags() -> dict:
    """{"seen": bool, "dismissed": bool}. Own tiny file rather than a settings
    key: settings.json only round-trips the keys listed in recordings.DEFAULTS."""
    try:
        d = json.loads(_onboarding_file().read_text())
        return {"seen": bool(d.get("seen")), "dismissed": bool(d.get("dismissed"))}
    except Exception:
        return {"seen": False, "dismissed": False}


def onboarding_save(seen: bool = True, dismissed: bool = True) -> None:
    try:
        f = _onboarding_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"seen": seen, "dismissed": dismissed}))
    except Exception as e:
        print(f"⚠️ could not save onboarding flag: {e}")


# Live onboarding state (set by the page via the "ob_step" message): while step 3
# («Спробуй тут») is open, a dictation result goes straight into the page's
# textarea through evaluateJavaScript — a ⌘V into our own WKWebView from an
# accessory app never arrives (04.12.2026).
_OB_LIVE: dict = {"step": 0, "win": None}


def onboarding_try_active() -> bool:
    return _OB_LIVE.get("step") == 3 and _OB_LIVE.get("win") is not None


def deliver_onboarding_text(text: str) -> bool:
    """Append *text* to the onboarding «try» field. True = handled (caller must
    not paste). Never raises."""
    win = _OB_LIVE.get("win")
    if _OB_LIVE.get("step") != 3 or win is None or not text:
        return False
    try:
        js = f"window.pysarOnbTry && window.pysarOnbTry({_encode(text)});"
        wv = getattr(win, "_webview", None)
        w = getattr(win, "_window", None)
        if wv is None or w is None or not w.isVisible():
            _OB_LIVE["step"] = 0  # window closed mid-onboarding: stop swallowing text
            return False
        from PyObjCTools import AppHelper

        AppHelper.callAfter(lambda: wv.evaluateJavaScript_completionHandler_(js, None))
        return True
    except Exception as e:
        print(f"⚠️ onboarding try-field delivery failed: {e}")
        return False


def first_run_pending() -> bool:
    """True while the welcome flag has never been written (clean first launch)."""
    return not onboarding_flags()["seen"]


def onboarding_needed(perms: dict, flags: dict | None = None) -> bool:
    """First run, or the two required permissions (mic, keyboard) are missing
    and the user has not waved the intro away."""
    f = flags if flags is not None else onboarding_flags()
    if not f["seen"]:
        return True
    missing = not (perms.get("mic") and perms.get("kbd"))
    return missing and not f["dismissed"]


def clear_older(days: int, now: float | None = None) -> int:
    """Delete dictation WAVs and meeting audio sessions older than ``days``.
    Transcripts (the text) are never touched. Returns the file count removed.
    Only ever called from the confirmed button, never on its own."""
    from .. import recordings as rec

    cutoff = (now if now is not None else time.time()) - max(1, int(days)) * 86400
    n = 0
    with contextlib.suppress(Exception):
        for p in rec.recordings_dir().glob("*.wav"):
            with contextlib.suppress(Exception):
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    n += 1
    with contextlib.suppress(Exception):
        for files in rec.meeting_sessions().values():
            if rec._session_mtime(files) < cutoff:
                for f in files:
                    with contextlib.suppress(Exception):
                        f.unlink()
                        n += 1
    return n


def _app_icon_uri() -> str:
    """The app mark as a small PNG data: URI for the sidebar/onboarding."""
    try:
        from AppKit import NSBitmapImageRep, NSImage, NSPNGFileType

        icns = Path(__file__).resolve().parents[2] / "assets" / "Pysar.icns"
        from AppKit import NSCompositingOperationSourceOver, NSGraphicsContext

        img = NSImage.alloc().initWithContentsOfFile_(str(icns))
        # 04.12: TIFFRepresentation carried every icns rep (~900 KB data URI on
        # each state push) — draw once into a single 128 px bitmap instead.
        rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
            None, 128, 128, 8, 4, True, False, "NSCalibratedRGBColorSpace", 0, 0)
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.setCurrentContext_(NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
        img.drawInRect_fromRect_operation_fraction_(((0, 0), (128, 128)), ((0, 0), (0, 0)), NSCompositingOperationSourceOver, 1.0)
        NSGraphicsContext.restoreGraphicsState()
        data = rep.representationUsingType_properties_(NSPNGFileType, None)
        return "data:image/png;base64," + base64.b64encode(bytes(data)).decode()
    except Exception:
        return ""


class _Extras:
    """State additions and JS-action handlers owned by the window itself."""

    def __init__(self, window: "SettingsWindow"):
        self._w = window
        self._icon: str | None = None
        self._perm_cache: tuple[float, dict] = (0.0, {})

    def perms(self) -> dict:
        t, v = self._perm_cache
        if time.monotonic() - t > 1.5 or not v:
            v = permissions_state()
            self._perm_cache = (time.monotonic(), v)
        return v

    def extend_state(self, state: dict, fresh: bool = False) -> dict:
        if self._icon is None:
            self._icon = _app_icon_uri()
        perms = self.perms()
        state["history"] = cached_history(force=fresh)[0]
        with contextlib.suppress(Exception):
            from .. import history as hj

            n, days = hj.journal_stats()
            state["hist_stats"] = {"dictations": n, "days": days}
        state["perms"] = perms
        state["app_icon"] = self._icon
        state["onboarding_show"] = onboarding_needed(perms)
        state["sb_compact"] = window_prefs()["sb_compact"]
        return state

    def _path(self, hid) -> Path | None:
        p = _hist_cache["paths"].get(hid) if isinstance(hid, str) else None
        return p if p is not None and p.exists() else None

    def _ui(self, key: str, **kw) -> str:
        from ..i18n import t

        try:
            return t(self._w._state_provider().get("ui_lang", "uk"), key, **kw)
        except Exception:
            return key

    def handlers(self) -> dict[str, Callable]:
        return {
            "hist_open": self.hist_open,
            "hist_reveal": self.hist_reveal,
            "hist_copy": self.hist_copy,
            "hist_copy_text": self.hist_copy_text,
            "hist_paste": self.hist_paste,
            "hist_poll": self.hist_poll,
            "sb_compact": lambda v=False: save_window_prefs(sb_compact=bool(v)),
            "voice_rename": self.voice_rename,
            "voice_assign": self.voice_assign,
            "perm_request": request_permission,
            "ob_finish": self.ob_finish,
            "ob_step": self.ob_step,
            "clear_older": self.clear_older,
            "show_log": self.show_log,
        }

    def hist_open(self, hid) -> None:
        p = self._path(hid)
        if p is not None:
            _open([str(p)])

    def hist_reveal(self, hid) -> None:
        p = self._path(hid)
        if p is not None:
            _open(["-R", str(p)])

    def hist_copy(self, hid) -> None:
        p = self._path(hid)
        if p is None or p.suffix != ".md":
            return
        with contextlib.suppress(Exception):
            text = _clean_md(p.read_text(encoding="utf-8", errors="replace"))
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=False)  # noqa: S603,S607
            self._w.refresh(notice=self._ui("v4.hist.copied"))

    def hist_copy_text(self, hid) -> None:
        """Скопіювати текст диктовки з журналу (id «j:…»)."""
        text = _hist_cache.get("rec", {}).get(hid) if isinstance(hid, str) else None
        if not text:
            return
        with contextlib.suppress(Exception):
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=False)  # noqa: S603,S607
            self._w.refresh(notice=self._ui("v4.hist.copied"))

    def hist_paste(self, hid) -> None:
        """«Вставити ще раз»: Settings у фокусі, тож у чуже поле вставити не
        можна. Текст стає «останньою диктовкою» й лягає в буфер — ⌃⌘V вставить
        у будь-яке поле. Якщо застосунок не дав зворотного виклику — лише буфер."""
        text = _hist_cache.get("rec", {}).get(hid) if isinstance(hid, str) else None
        if not text:
            return
        with contextlib.suppress(Exception):
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=False)  # noqa: S603,S607
        cb = self._w._handlers.get("hist_set_last")
        if cb is not None:
            with contextlib.suppress(Exception):
                cb(text)
        with contextlib.suppress(Exception):
            en = self._w._state_provider().get("ui_lang") == "en"
            self._w.refresh(
                notice="Text is on the clipboard. Press ⌃⌘V in any field."
                if en else "Текст у буфері. Натисни ⌃⌘V у потрібному полі."
            )

    def voice_rename(self, v) -> None:
        """{id, raw, name}: ім'я голосу для всіх його реплік (порожнє — скинути)."""
        p = self._path(v.get("id")) if isinstance(v, dict) else None
        raw = str(v.get("raw") or "")[:80] if isinstance(v, dict) else ""
        if p is None or p.suffix != ".md" or not raw:
            return
        with contextlib.suppress(Exception):
            side = load_voice_names(p)
            name = str(v.get("name") or "").strip()[:60]
            if name and name != raw:
                side["names"][raw] = name
            else:
                side["names"].pop(raw, None)
            save_voice_names(p, side)
            self._w.refresh(fresh=True)

    def voice_assign(self, v) -> None:
        """{id, i, raw}: призначити голос репліці №i (порожнє raw — зняти)."""
        p = self._path(v.get("id")) if isinstance(v, dict) else None
        if p is None or p.suffix != ".md":
            return
        with contextlib.suppress(Exception):
            i = str(int(v.get("i")))
            raw = str(v.get("raw") or "").strip()[:80]
            side = load_voice_names(p)
            if raw:
                side["turns"][i] = raw
            else:
                side["turns"].pop(i, None)
            save_voice_names(p, side)
            self._w.refresh(fresh=True)

    def hist_poll(self, _v=None) -> None:
        """Раз на ~2 с, поки відкрита Історія: підтягнути нове (зустріч, що
        дописується, свіжа диктовка). Пушимо лише коли знімок змінився."""
        items, _ = cached_history()
        sig = "|".join(
            f"{h['id']}:{h.get('words', 0)}:{int(bool(h.get('live')))}" for h in items[:30]
        )
        if sig != _hist_cache.get("sig"):
            _hist_cache["sig"] = sig
            self._w.refresh()

    def ob_step(self, value=None) -> None:
        try:
            _OB_LIVE["step"] = int(value or 0)
            _OB_LIVE["win"] = self._w
        except Exception:
            _OB_LIVE["step"] = 0

    def ob_finish(self, value=None) -> None:
        _OB_LIVE["step"] = 0
        value = value if isinstance(value, dict) else {}
        onboarding_save(seen=True, dismissed=True)
        lang = value.get("lang")
        setter = self._w._handlers.get("set_dictation_lang")
        if lang and setter is not None:
            with contextlib.suppress(Exception):
                setter(lang)

    def clear_older(self, days) -> None:
        try:
            n = clear_older(int(days))
        except Exception:
            n = 0
        _hist_cache["t"] = 0.0
        self._w.refresh(notice=self._ui("v4.clear.done", n=n), fresh=True)

    def show_log(self) -> None:
        from ..paths import data_dir

        log = data_dir() / "pysar.log"
        _open(["-R", str(log)] if log.exists() else [str(data_dir())])


# ── HTML/CSS/JS asset ────────────────────────────────────────────────────────
# Single document, system font (SF), warm neutrals + petrol accent (#0a5a6b /
# dark #4cc3d1, the v4 tray tokens), light/dark aware via prefers-color-scheme.

_TEMPLATE = r"""<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--tx:#1d1d1f;--mut:rgba(60,60,67,.74);--line:rgba(60,60,67,.12);--fill:rgba(120,120,128,.14);--fill2:rgba(120,120,128,.22);--acc:#0a5a6b;--acc-tx:#fff;--accsel:rgba(10,90,107,.11);
--win:#fff;--sb:#f3f1ee;--card:#faf9f7;--cardb:rgba(60,60,67,.10);--red:#b3261e;--ok:#1d6b32;--warn:#b45f06;--ctl:#fff;--ctlb:rgba(60,60,67,.18);color-scheme:light}
@media (prefers-color-scheme: dark){:root{--tx:#f5f5f7;--mut:rgba(235,235,245,.68);--line:rgba(255,255,255,.10);--fill:rgba(120,120,128,.26);--fill2:rgba(120,120,128,.36);--acc:#4cc3d1;--acc-tx:#04222a;--accsel:rgba(76,195,209,.17);
--win:#1e1e20;--sb:#28282b;--card:#262629;--cardb:rgba(255,255,255,.08);--red:#ff8a80;--ok:#30d158;--warn:#ff9f0a;--ctl:#3a3a3e;--ctlb:rgba(255,255,255,.16);color-scheme:dark}}
*{box-sizing:border-box;margin:0}
html,body{height:100%}
body{font:13px/1.35 -apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif;background:var(--win);color:var(--tx);-webkit-font-smoothing:antialiased;user-select:none;-webkit-user-select:none;overflow:hidden}
input,textarea{user-select:text;-webkit-user-select:text}
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-thumb{background:var(--fill2);border-radius:999px;border:2px solid transparent;background-clip:padding-box}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer}
button:disabled{opacity:.45;cursor:default}
.app{display:flex;height:100vh;width:100vw}
.sb{width:208px;background:var(--sb);border-right:1px solid var(--line);padding:44px 12px 14px;display:flex;flex-direction:column;flex:none}
.sb h4{font-size:11px;font-weight:600;color:var(--mut);padding:12px 10px 4px;letter-spacing:.02em}
.sb{transition:width .24s cubic-bezier(.3,.7,.2,1),padding .24s cubic-bezier(.3,.7,.2,1);overflow:hidden}
.nav span,.sbf>span{white-space:nowrap;overflow:hidden;transition:opacity .14s ease,width .24s cubic-bezier(.3,.7,.2,1)}
.sb h4{white-space:nowrap;overflow:hidden;transition:opacity .14s ease,font-size .2s,margin .2s,padding .2s,height .2s}
.sbtog{margin-left:auto;width:28px;height:28px;border-radius:7px;display:flex;align-items:center;justify-content:center;color:var(--mut);flex:none}
.sbtog:hover{background:var(--fill);color:var(--tx)}
.sbtog svg{transition:transform .24s cubic-bezier(.3,.7,.2,1)}
.sb.compact{width:72px;padding-left:10px;padding-right:10px;padding-top:52px}
.sb.compact .nav{justify-content:center;padding:0;gap:0}
.sb.compact .nav span,.sb.compact .sbf>span{opacity:0;width:0}
.sb.compact h4{opacity:1;font-size:0;height:1px;padding:0;margin:10px 6px;background:var(--line)}
.sb.compact .sbf{flex-direction:column;gap:8px;padding:8px 0}
.sb.compact .sbtog{margin:0}
.sb.compact .sbtog svg{transform:rotate(180deg)}
@media (prefers-reduced-motion:reduce){.sb,.nav span,.sbf>span,.sb h4,.sbtog svg{transition:none}}
.nav{display:flex;align-items:center;gap:10px;height:32px;padding:0 10px;border-radius:8px;width:100%;text-align:left}
.nav:hover{background:var(--fill)}
.nav.on{background:var(--accsel);color:var(--acc);font-weight:600}
.nav .i{flex:none}
.sbf{margin-top:auto;display:flex;align-items:center;gap:10px;padding:8px 6px}
.sbf img{border-radius:7px}.sbf span{font-weight:600}
.main{flex:1;min-width:0;display:flex;flex-direction:column;position:relative}
.view{display:none;flex-direction:column;min-height:0;flex:1}
.view.on{display:flex}
.vh{padding:26px 32px 12px;flex:none}
h1{font-size:22px;line-height:28px;font-weight:700;letter-spacing:-.01em}
h2.dt{font-size:22px;line-height:28px;font-weight:700;letter-spacing:-.01em}
.scroll{overflow:auto;padding:0 32px 28px;flex:1;min-height:0}
.cap,.sub,.help{font-size:11.5px;color:var(--mut);line-height:1.3}
.num{font-variant-numeric:tabular-nums}
.sec-title{font-size:11.5px;font-weight:600;color:var(--mut);margin:22px 0 6px 2px;letter-spacing:.01em}
.scroll > .sec-title:first-child{margin-top:0}
.tag,.badge-beta{font-size:10.5px;font-weight:600;padding:1px 6px;border-radius:5px;background:var(--fill);color:var(--mut);margin-left:6px;vertical-align:1px;letter-spacing:0;text-transform:none}
section,.card{background:var(--card);border:1px solid var(--cardb);border-radius:10px;overflow:hidden}
.note,.ai{font-size:11.5px;color:var(--mut);margin:6px 2px 0;line-height:1.45}
.notice{font-size:12px;color:var(--acc);margin:0 2px 8px;min-height:0}
.row{display:flex;align-items:center;justify-content:space-between;gap:16px;min-height:44px;padding:8px 14px;border-bottom:1px solid var(--line)}
.row:last-child{border-bottom:0}
.row.disabled{opacity:.45;pointer-events:none}
.row.blk{display:block}
.row .body,.lab{display:flex;flex-direction:column;gap:2px;min-width:0;flex:1}
.row .label{font-weight:500}
.row .help{white-space:normal}
.ctl{display:flex;align-items:center;gap:8px;flex:none}
.sp{flex:1}
/* controls */
button.btn,.row button,.pform button,.addbtn,.hero button,.ob button.btn,.acts button,.fbar button{height:28px;padding:0 12px;border-radius:7px;background:var(--ctl);border:1px solid var(--ctlb);box-shadow:0 1px 0 rgba(0,0,0,.05);font-weight:500;white-space:nowrap;transition:transform .12s}
button:active{transform:scale(.98)}
button.primary,button.pri{background:var(--acc)!important;border-color:var(--acc)!important;color:var(--acc-tx);font-weight:600}
img#appicon:not([src]),img#appicon2:not([src]){visibility:hidden}
button.ghost,.iconbtn.ghost{background:transparent!important;border-color:transparent!important;box-shadow:none!important;color:var(--acc)}
button.danger{background:transparent!important;border-color:transparent!important;box-shadow:none!important;color:var(--red)}
.iconbtn,.clearbtn{font-size:13px}
/* ЄДИНА ЛОГІКА КНОПОК (05.12): одна висота 28, один радіус 7, один набір значків (svg 16, штрих 1.5). */
button.primary,button.ghost,button.danger,button.pri,button.iconbtn,button.clearbtn,.pc-back{height:28px;padding:0 12px;border-radius:7px;border:1px solid var(--ctlb);font-weight:500;white-space:nowrap;display:inline-flex;align-items:center;justify-content:center;gap:6px}
button.primary,button.pri{font-weight:600}
button.iconbtn{padding:0 10px}
button.clearbtn{width:28px;padding:0;color:var(--mut)!important}
button.clearbtn:hover{background:var(--fill)!important;color:var(--tx)!important}
button.danger.clearbtn:hover{color:var(--red)!important}
.ic{flex:none;display:block}
.addbtn{width:100%;margin-top:6px;color:var(--acc)}
button:focus-visible,select:focus-visible,.nav:focus-visible,.item:focus-visible,.lt:focus-visible,.seg button:focus-visible,.toggle:focus-within,summary:focus-visible,input:focus-visible,textarea:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
select{appearance:none;-webkit-appearance:none;font:inherit;color:var(--tx);height:28px;padding:0 26px 0 11px;border-radius:7px;background-color:var(--ctl);border:1px solid var(--ctlb);box-shadow:0 1px 0 rgba(0,0,0,.05);min-width:120px;max-width:260px;cursor:pointer;
background-image:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='10' height='12' viewBox='0 0 10 12'><path d='M2 4.5 5 1.8 8 4.5M2 7.5 5 10.2 8 7.5' fill='none' stroke='%23888' stroke-width='1.4' stroke-linecap='round' stroke-linejoin='round'/></svg>");background-repeat:no-repeat;background-position:right 9px center}
select[hidden-ctl]{display:none}
.toggle{position:relative;width:38px;height:22px;flex:none;display:inline-block}
.toggle input{opacity:0;position:absolute;inset:0;width:100%;height:100%;margin:0;cursor:pointer;z-index:2}
.toggle .track{position:absolute;inset:0;background:var(--fill2);border-radius:11px;transition:background .15s;pointer-events:none}
.toggle .knob{position:absolute;top:2px;left:2px;width:18px;height:18px;background:#fff;border-radius:50%;transition:transform .15s;box-shadow:0 1px 3px rgba(0,0,0,.3);pointer-events:none}
.toggle input:checked + .track{background:var(--acc)}
.toggle input:checked + .track + .knob{transform:translateX(16px)}
@media (prefers-color-scheme: dark){.toggle input:checked + .track + .knob{background:#04222a}}
.seg{display:inline-flex;background:var(--fill);border-radius:7px;padding:2px;gap:2px;height:28px;flex:none}
.seg button{height:24px!important;padding:0 12px!important;border-radius:5px!important;border:0!important;background:transparent!important;box-shadow:none!important;font-weight:500;color:var(--tx)}
.seg button.on{background:var(--ctl)!important;box-shadow:0 1px 3px rgba(0,0,0,.18)!important;font-weight:600}
@media (prefers-color-scheme: dark){.seg button.on{background:rgba(255,255,255,.20)!important}}
.step{display:inline-flex;align-items:center;height:28px;border:1px solid var(--ctlb);border-radius:7px;background:var(--ctl);overflow:hidden;flex:none}
.step button{width:28px;height:100%!important;padding:0!important;border:0!important;border-radius:0!important;display:flex;align-items:center;justify-content:center;background:transparent!important;box-shadow:none!important;color:var(--mut);font-size:15px}
.step span{min-width:70px;text-align:center;font-variant-numeric:tabular-nums;padding:0 4px;white-space:nowrap}
kbd,.key{display:inline-flex;align-items:center;justify-content:center;min-width:26px;height:26px;padding:0 7px;border-radius:6px;background:var(--ctl);border:1px solid var(--ctlb);box-shadow:0 1px 0 var(--ctlb);font:inherit;font-weight:500;font-size:12px}
kbd.muted{opacity:.5;border-style:dashed;font-weight:400}
kbd.on{background:var(--acc);color:var(--acc-tx);border-color:transparent}
.kg{display:inline-flex;gap:4px}
.flag{border-radius:50%;flex:none;display:block;object-fit:cover}
.meter,.plang .meter{display:inline-block;flex:1;min-width:40px;height:6px;border-radius:3px;background:var(--fill2);overflow:hidden}
.meter i{display:block;height:100%;background:var(--acc);border-radius:3px;width:0;transition:width .2s}
.meter.over i{background:var(--red)}
.pbar{height:6px;border-radius:3px;background:var(--fill2);overflow:hidden}
.pbar i{display:block;height:100%;background:var(--acc);width:0;transition:width .3s}
.rrow{display:flex;align-items:center;gap:10px}
.rrow input[type=range]{width:150px;accent-color:var(--acc);cursor:pointer}
.rrow .rval{font-size:12px;color:var(--mut);font-variant-numeric:tabular-nums;min-width:38px;text-align:right}
textarea,.pform input[type=text]{width:100%;font:inherit;color:var(--tx);background:var(--ctl);border:1px solid var(--ctlb);border-radius:7px;padding:8px 10px;resize:vertical;outline:0;line-height:1.4}
textarea:focus,.pform input:focus{box-shadow:0 0 0 2px var(--acc)}
.pform input[type=text]{margin-bottom:10px;height:32px}
#hint-text{min-height:70px}
details summary{list-style:none;cursor:pointer}details summary::-webkit-details-marker{display:none}
.more summary{display:flex;align-items:center;justify-content:space-between;min-height:40px;padding:0 14px;color:var(--acc);font-weight:500}
.more summary svg{transition:transform .15s}.more[open] summary svg{transform:rotate(90deg)}
.more[open] summary{border-bottom:1px solid var(--line)}
.adv>summary{display:flex;align-items:center;gap:8px;min-height:36px;padding:0 4px;font-weight:600}
.adv>summary svg{transition:transform .15s;color:var(--mut)}.adv[open]>summary svg{transform:rotate(90deg)}
.adv>summary em{font-style:normal;margin-left:6px;font-weight:400;font-size:11.5px;color:var(--mut)}
.adv[open]>summary{margin-bottom:6px}
.st{display:inline-flex;align-items:center;gap:5px;font-weight:500}.st.ok{color:var(--ok)}.st.no{color:var(--warn)}
.foot{margin-top:20px;text-align:center}.foot a{color:var(--acc);cursor:pointer}
/* profiles */
.pgroup{margin-top:14px}.pgroup:first-child{margin-top:0}
.plang{display:flex;align-items:center;gap:10px;margin:0 2px 6px}
.plang .name{font-weight:600}
.plang .count{font-size:11px;color:var(--mut);font-variant-numeric:tabular-nums}
.prow{display:flex;align-items:center;gap:10px;padding:8px 14px;min-height:44px;border-bottom:1px solid var(--line)}
.prow:last-child{border-bottom:0}
.prow .pname{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.prow .pname.off{color:var(--mut)}
.pform{margin:0;padding:13px 14px;border-bottom:1px solid var(--line);background:var(--fill)}
.pform.warn{background:transparent;border:1px solid var(--red);border-radius:10px;margin-top:8px}
.pform label{display:block;font-size:11px;color:var(--mut);margin:0 0 4px;font-weight:600}
.pform select{margin-bottom:10px}
.pform .frow{display:flex;gap:9px;align-items:center;justify-content:flex-end}
.pform .frow .est{margin-right:auto;font-size:11px;color:var(--mut)}
.srow{display:flex;align-items:center;gap:10px;padding:8px 14px;min-height:48px;border-bottom:1px solid var(--line)}
.srow:last-child{border-bottom:0}
.srow .sbody{flex:1;min-width:0}.srow .sname{font-weight:500}
.srow .smeta{color:var(--mut);font-size:11.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.srow .spill{font-size:11px;font-weight:600;color:var(--acc);border:1px solid var(--acc);border-radius:999px;padding:1px 9px}
.setmembers{display:flex;flex-direction:column;gap:7px;max-height:210px;overflow:auto;margin-bottom:10px}
.setmembers label{display:flex;align-items:center;gap:9px;margin:0;font-size:13px;font-weight:400;color:var(--tx)}
.setmembers .mlang{margin-left:auto;font-size:11px;color:var(--mut)}
.ksrow{display:flex;align-items:center;gap:10px;min-height:44px;padding:6px 14px;border-bottom:1px solid var(--line)}
.ksrow:last-child{border-bottom:0}
.ksrow .kslabel{flex:1;display:flex;align-items:center;gap:10px}
#lang-hotkeys{background:var(--card);border:1px solid var(--cardb);border-radius:10px;overflow:hidden}
#lang-hotkeys details{border-top:1px solid var(--line)}
/* hero */
.hero{display:flex;align-items:center;gap:20px;padding:18px 20px;border-radius:12px;background:var(--card);border:1px solid var(--cardb)}
.kbig{min-width:112px;height:76px;border-radius:12px;background:var(--ctl);border:1px solid var(--ctlb);box-shadow:0 2px 0 var(--ctlb),0 6px 14px rgba(0,0,0,.08);display:flex;flex-direction:column;justify-content:space-between;align-items:flex-start;padding:10px 12px;flex:none}
.kbig .kt{font-size:12px;font-weight:500;color:var(--mut)}
.kbig.rec{border-color:var(--acc);animation:pulse 1.2s ease-in-out infinite}
@keyframes pulse{50%{opacity:.55}}
@media (prefers-reduced-motion:reduce){.kbig.rec{animation:none}}
.ht{display:flex;flex-direction:column;gap:3px;flex:1}.ht b{font-size:15px;font-weight:600}
/* drop */
.drop{display:flex;flex-direction:column;align-items:center;gap:8px;text-align:center;padding:24px;border:1.5px dashed var(--ctlb);border-radius:12px;background:var(--card);color:var(--mut)}
.drop b{color:var(--tx);font-size:15px;font-weight:600}
.drop button{margin-top:6px}
.qrow{display:flex;align-items:center;gap:10px;min-height:44px;padding:6px 14px;border-bottom:1px solid var(--line)}
.qrow:last-child{border-bottom:0}
.qrow .qn{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.qrow .qs{font-size:11.5px;color:var(--mut);white-space:nowrap}
.qrow a{color:var(--acc);cursor:pointer;text-decoration:none;font-weight:500}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.pbank{display:flex;gap:6px;margin-top:10px;align-items:center}
.pbank select{flex:1;min-width:0;max-width:none}
.pbank input{flex:1;min-width:0;height:28px;border:1px solid var(--ctlb);border-radius:7px;background:var(--ctl);color:var(--tx);padding:0 10px;font:inherit}
.pbank input:focus{outline:0;box-shadow:0 0 0 2px var(--acc)}
.hintcnt{margin-top:8px}
/* history */
.srch{display:flex;gap:10px;padding:0 32px 14px;flex:none}
.field{display:flex;align-items:center;gap:8px;height:32px;padding:0 10px;border-radius:7px;background:var(--fill);color:var(--mut);flex:1}
.field input{flex:1;background:none;border:0;outline:0;font:inherit;color:var(--tx);min-width:0;box-shadow:none}
.field:focus-within{box-shadow:0 0 0 2px var(--acc)}
.split{display:flex;flex:1;min-height:0;border-top:1px solid var(--line)}
.list{width:296px;flex:none;overflow:auto;padding:4px 10px 16px;border-right:1px solid var(--line)}
.dayh{font-size:11.5px;font-weight:600;color:var(--mut);padding:12px 8px 4px}
.item{display:flex;gap:10px;align-items:flex-start;width:100%;text-align:left;padding:8px;border-radius:8px}
.item:hover{background:var(--fill)}.item.on{background:var(--accsel)}
.item .ti{color:var(--mut);margin-top:1px;flex:none}.item.on .ti{color:var(--acc)}
.item .tx{display:flex;flex-direction:column;gap:2px;min-width:0}
.item b{font-weight:500;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.item em{font-style:normal;font-size:11.5px;color:var(--mut)}
.detail{flex:1;min-width:0;padding:20px 24px;overflow:auto}
.det{display:flex;flex-direction:column;gap:14px}
.keepline{margin:0 32px 8px;padding:8px 12px;border-radius:9px;background:var(--card);border:1px solid var(--cardb);font-size:12px;color:var(--mut);line-height:1.45}
.keepline b{color:var(--tx);font-weight:600}
.livebadge{display:inline-flex;align-items:center;gap:6px;font-size:11px;font-weight:600;color:var(--red)}
.livebadge i{width:7px;height:7px;border-radius:50%;background:var(--red);animation:lv 1.4s ease-in-out infinite}
@keyframes lv{50%{opacity:.25}}
@media (prefers-reduced-motion:reduce){.livebadge i{animation:none}}
.item.live{box-shadow:inset 3px 0 0 var(--red)}
.det .meta{display:flex;flex-wrap:wrap;gap:6px}
.det .meta span{font-size:11.5px;padding:2px 8px;border-radius:999px;background:var(--fill);color:var(--mut)}
.det .orig{font-size:12.5px;line-height:1.55;color:var(--mut);white-space:pre-wrap;user-select:text;-webkit-user-select:text;padding:10px 12px;border-radius:9px;background:var(--card);border:1px solid var(--cardb)}
.det .lbl{font-size:11px;font-weight:600;color:var(--mut);letter-spacing:.02em}
#v-dict{position:relative}
.pcanvas{position:absolute;inset:0;z-index:6;background:var(--win);display:flex;flex-direction:column}
.pcanvas[hidden]{display:none}
.pcanvas:not([hidden]){animation:pcin .16s ease-out}
@keyframes pcin{from{opacity:0;transform:translateX(14px)}to{opacity:1;transform:none}}
@media (prefers-reduced-motion:reduce){.pcanvas:not([hidden]){animation:none}}
.pc-head{padding:26px 32px 10px;flex:none;display:flex;flex-direction:column;gap:6px;align-items:flex-start}
.pc-head h1{font-size:20px;font-weight:700}
.pc-back{padding:0 10px 0 6px;color:var(--acc);font-weight:600;border-color:transparent;gap:4px}
.pc-back:hover{background:var(--fill)}
.pc-body{flex:1;min-height:0;overflow:auto;padding:6px 32px 28px;width:100%;box-sizing:border-box}
.pc-foot{flex:none;padding:12px 32px;border-top:1px solid var(--line);background:var(--win)}
.pc-adv>summary{cursor:pointer;font-weight:600;color:var(--mut);min-height:30px;display:flex;align-items:center;margin-bottom:8px}
.pc-adv .penh{margin-top:2px}
.pcanvas .pform{background:transparent;border:0;padding:0}
.prow.editing{background:var(--fill)}
.pform.inl{margin:6px 0 10px;padding:14px;border-radius:10px;background:var(--card);border:1px solid var(--cardb)}
.pform.inl textarea{width:100%;box-sizing:border-box}
.pform.inl .frow{margin-top:4px}
#prof-open{cursor:pointer}
#prof-open:hover{background:var(--fill)}
#prof-open .go{color:var(--mut);display:flex}
.pc-foot{display:flex;gap:9px;align-items:center;justify-content:flex-end}
.pc-foot button{height:28px;padding:0 16px;border-radius:7px;background:var(--ctl);border:1px solid var(--ctlb);font-weight:500}
.pc-foot button.primary{background:var(--acc);color:var(--acc-tx);border-color:transparent}
.pc-adv>summary{list-style:none}.pc-adv>summary::-webkit-details-marker{display:none}
.pc-adv>summary svg{transition:transform .15s;margin-right:6px}.pc-adv[open]>summary svg{transform:rotate(90deg)}
.pcard{display:flex;flex-direction:column;gap:16px}
.ppart{display:flex;flex-direction:column;gap:6px}
.ptitle{font-size:12px;font-weight:600}
.phint{font-size:11.5px;color:var(--mut);line-height:1.4}
.pgrid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.pgrid select{width:100%}
.pcheck{display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer}
.pcheck input{accent-color:var(--acc)}
.penh{display:flex;flex-direction:column;gap:10px;padding:10px 12px;border-radius:9px;background:var(--card);border:1px solid var(--cardb)}
.pcard textarea{min-height:44px}
.pform .pcheck{display:flex;align-items:center;gap:8px;margin:2px 0}
.pform .pcheck input{margin:0;width:16px;height:16px}
.penh .pgrid{margin-bottom:8px}
.turns{display:flex;flex-direction:column;gap:12px}
.turn{display:grid;grid-template-columns:150px 1fr;gap:12px;align-items:start}
.turn .w{font-size:11.5px;font-weight:600;line-height:1.5;display:flex;flex-direction:column;gap:1px}
.turn .w .vname{text-align:left;font:inherit;font-weight:600;padding:1px 4px;margin:-1px -4px;border-radius:5px;color:inherit;overflow-wrap:anywhere}
.turn .w .vname:hover{background:var(--fill)}
.turn .w .vinp{width:100%;height:22px;font:inherit;font-weight:600;border:1px solid var(--acc);border-radius:5px;background:var(--ctl);color:var(--tx);padding:0 4px;outline:0}
.turn .w .vunk{font-weight:500;color:var(--warn);white-space:nowrap}
.turn .w .vasg{text-align:left;font-size:11px;font-weight:500;color:var(--mut);padding:0;white-space:nowrap;align-self:flex-start}
.turn:hover .w .vasg{color:var(--acc)}
.turn .w .vasg:hover{text-decoration:underline}
.turn .w .vsel{height:24px;font-size:11px;width:140px;max-width:none;padding-left:4px}
.turn .w em{font-style:normal;font-weight:400;color:var(--mut);font-variant-numeric:tabular-nums}
.turn .x{font-size:13px;line-height:1.55;user-select:text;-webkit-user-select:text}
.turn.v0 .w{color:var(--acc)}.turn.v1 .w{color:var(--warn)}.turn.v2 .w{color:var(--ok)}.turn.v3 .w{color:var(--red)}
.voices{display:flex;flex-wrap:wrap;gap:6px}
.det .body{font-size:13px;line-height:1.6;white-space:pre-wrap;user-select:text;-webkit-user-select:text}
.acts{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:4px}
.empty{color:var(--mut);padding:28px 8px;text-align:center;line-height:1.5}
/* onboarding */
.ob{display:none;position:fixed;inset:0;background:var(--win);flex-direction:column;z-index:20}
.ob.on{display:flex}
.obc{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;padding:32px 120px 8px;text-align:center;overflow:auto}
.obc .card{width:100%;text-align:left;margin-top:8px}
.lead{color:var(--mut);font-size:13px;max-width:440px}
.appimg{width:72px;height:72px;border-radius:16px;box-shadow:0 6px 18px rgba(0,0,0,.2)}
.obf{display:flex;align-items:center;gap:10px;padding:16px 32px 22px;position:relative}
.obf .btn{height:32px!important;padding:0 18px!important}
.dots{display:flex;gap:6px;position:absolute;left:50%;transform:translateX(-50%);bottom:34px}
.dots i{width:7px;height:7px;border-radius:50%;background:var(--fill2)}.dots i.on{background:var(--acc)}
.kbig.big{width:168px;height:112px;padding:14px 16px;margin:6px 0}
.try{width:100%;display:flex;flex-direction:column;gap:6px;text-align:left}
.try textarea{height:64px;min-height:64px;resize:none;background:var(--card)}
.lnk{color:var(--acc);font-weight:500;margin-top:2px}
.lgrid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;width:100%;max-width:440px;margin-top:4px}
.lt{display:flex;align-items:center;gap:12px;height:48px;padding:0 14px;border-radius:10px;background:var(--card);border:1px solid var(--cardb);text-align:left;font-weight:500}
.lt.on{border-color:var(--acc);background:var(--accsel);box-shadow:inset 0 0 0 1px var(--acc)}
.confirm{display:none;align-items:center;gap:8px}
.confirm.on{display:flex}
.kslist{background:var(--card);border:1px solid var(--cardb);border-radius:10px;overflow:hidden}
</style>
</head>
<body>
<div class="app" id="app">
<aside class="sb" id="sb">
  <h4 data-i18n="v4.work">Робота</h4>
  <button class="nav on" data-v="hist"><svg class="i" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"/><path d="M8 4.6V8l2.4 1.6"/></svg><span data-i18n="v4.nav.hist">Історія</span></button>
  <h4 data-i18n="settings">Налаштування</h4>
  <button class="nav" data-v="dict"><svg class="i" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="5.6" y="1.8" width="4.8" height="8" rx="2.4"/><path d="M3.4 7.6a4.6 4.6 0 0 0 9.2 0M8 12.2v2"/></svg><span data-i18n="sec.dictation">Диктовка</span></button>
  <button class="nav" data-v="meet"><svg class="i" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2 8h1.6M5 5.2v5.6M8 2.8v10.4M11 5.2v5.6M12.4 8H14"/></svg><span data-i18n="v4.nav.meet">Зустрічі й файли</span></button>
  <button class="nav" data-v="sys"><svg class="i" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="2.2"/><path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M3.6 12.4l1.1-1.1M11.3 4.7l1.1-1.1"/></svg><span data-i18n="sec.system">Система</span></button>
  <div class="sbf"><img id="appicon" width="28" height="28" alt=""><span>Писар</span><button class="sbtog" id="sb-tog" type="button" aria-label="Згорнути панель"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="12" height="10" rx="2.5"/><path d="M6 3.4v9.2M10.6 6.6 9.2 8l1.4 1.4"/></svg></button></div>
</aside>
<main class="main" id="main">

<!-- ═════════ ІСТОРІЯ ═════════ -->
<div class="view on" id="v-hist">
  <header class="vh"><h1 data-i18n="v4.nav.hist">Історія</h1></header>
  <div class="srch">
    <label class="field"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><circle cx="7" cy="7" r="4.4"/><path d="m10.4 10.4 3.2 3.2"/></svg><input id="h-q" data-i18n-ph="v4.hist.search" placeholder="Шукати в диктовках і зустрічах" aria-label="Search"></label>
    <div class="seg" id="h-kind"><button class="on" data-k="all" data-i18n="v4.hist.all">Усе</button><button data-k="dict" data-i18n="v4.hist.dict">Диктовки</button><button data-k="meet" data-i18n="v4.hist.meet">Зустрічі</button></div>
  </div>
  <div class="keepline" id="h-keep"></div>
  <div class="split">
    <div class="list" id="h-list"></div>
    <div class="detail" id="h-detail"></div>
  </div>
</div>

<!-- ═════════ ДИКТОВКА ═════════ -->
<div class="view" id="v-dict">
  <header class="vh"><h1 data-i18n="sec.dictation">Диктовка</h1></header>
  <div class="scroll" id="sc-dict">
    <section class="hero">
      <div class="kbig" id="kbig"><span class="kt" data-i18n="v4.hk.key">клавіша</span><kbd id="hk-toggle" style="min-width:60px;height:30px;font-size:14px"></kbd></div>
      <div class="ht"><b data-i18n="hotkey.help">Тап — почати, ще тап — зупинити</b><span class="cap" data-i18n="hotkey.label">Клавіша диктовки</span></div>
      <button class="primary" id="hk-toggle-btn" data-i18n="hotkey.change">Змінити…</button>
    </section>

    <div class="sec-title" data-i18n="v4.dict.how">Як диктувати</div>
    <section>
      <div class="row">
        <div class="body"><div class="label" data-i18n="dict.mode">Режим диктовки</div>
          <div class="help" data-i18n="dict.modeHelp">Звичайний — розпізнає весь запис у кінці</div></div>
        <select id="dictmode" data-seg></select>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="snd.label">Звук на початку й у кінці диктовки</div>
          <div class="help" data-i18n="snd.help">Тихий дзвіночок: ти чуєш, що запис пішов і що закінчився</div></div>
        <label class="toggle"><input type="checkbox" id="snd-on"><span class="track"></span><span class="knob"></span></label>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="snd.meetLabel">Звук на початку й у кінці запису зустрічі</div>
          <div class="help" data-i18n="snd.meetHelp">Ще тихіший за диктовку; грає до старту й після кінця запису, у запис не потрапляє</div></div>
        <label class="toggle"><input type="checkbox" id="snd-meet"><span class="track"></span><span class="knob"></span></label>
      </div>
      <div class="row" id="snd-vol-row">
        <div class="body"><div class="label" data-i18n="snd.vol">Гучність звуку</div></div>
        <select id="snd-vol" data-seg></select>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="whisp.label">Режим шепоту</div>
          <div class="help" data-i18n="whisp.help">Для тихої мови: нижчий поріг голосу й сильніше підсилення. Вимкни, коли говориш звичайно; на фоні телевізора краще не вмикати</div></div>
        <label class="toggle"><input type="checkbox" id="whisp-on"><span class="track"></span><span class="knob"></span></label>
      </div>
    </section>

    <div class="sec-title" data-i18n="langhk.label">Мови швидкого перемикання</div>
    <div id="lang-hotkeys"></div>
    <div class="note" data-i18n="langhk.help">Перемикай мову розпізнавання з будь-якого застосунку.</div>

    <div class="sec-title" data-i18n="pscreen.title">Профілі для мови</div>
    <section>
      <div class="row" id="prof-open" role="button" tabindex="0">
        <div class="body"><div class="label" id="prof-open-l">Профілі</div>
          <div class="help" data-i18n="prof.open.help">Підкажіть Писарю, про що ви диктуєте, і він краще впізнає ваші слова</div></div>
        <span class="go" id="prof-open-ico" aria-hidden="true"></span>
      </div>
    </section>
    <div class="notice" id="notice"></div>
    <span id="prof-sub" hidden></span>
    <div class="pcanvas" id="profpage" hidden>
      <div class="pc-head">
        <button type="button" class="pc-back" id="prof-back"></button>
        <h1 id="prof-h1"></h1>
        <div class="ai" data-i18n="pscreen.ai" style="margin:0">Профіль підказує Писарю, про що ви говорите.</div>
      </div>
      <div class="pc-body">
        <div id="groups"></div>
    <section style="margin-top:18px">
      <div class="row">
        <div class="body"><div class="label" data-i18n="copyai.label">Скопіювати промпт для AI</div>
          <div class="help" data-i18n="copyai.help">Встав у ChatGPT / Gemini / Claude — він напише профілі як JSON, які ти імпортуєш нижче.</div></div>
        <button class="ghost" id="copy-ai" data-i18n="copyai.btn">Скопіювати</button>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="import.label">Імпорт профілів</div>
          <div class="help" data-i18n="import.help">Встав JSON, який повернув AI</div></div>
        <button class="ghost" id="import-toggle" data-i18n="import.btn">Імпорт…</button>
      </div>
      <div id="import-panel" hidden>
        <div class="pform">
          <label data-i18n="import.paste">Встав JSON сюди</label>
          <textarea id="import-text" placeholder='[{"name":"…","language":"uk","prompt":"…"}]'></textarea>
          <div class="frow" style="margin-top:10px">
            <button class="ghost" id="import-cancel" data-i18n="import.cancel">Скасувати</button>
            <button class="primary" id="import-do" data-i18n="import.do">Імпортувати</button>
          </div>
        </div>
        <div id="import-conflict" class="pform warn" hidden style="margin:10px">
          <div id="import-conflict-msg" style="margin-bottom:10px"></div>
          <div class="frow">
            <button class="ghost" id="import-conflict-cancel" data-i18n="import.conflict.cancel">Скасувати</button>
            <button class="primary" id="import-conflict-overwrite" data-i18n="import.conflict.overwrite">Перезаписати</button>
          </div>
        </div>
      </div>
    </section>

      </div>
    </div>

    <div class="sec-title" data-i18n="psec.sets">Набори профілів</div>
    <div id="sets"></div>
    <div class="note" data-i18n="sets.help">⌃⌥‹цифра› вмикає весь набір профілів одразу.</div>
    <div id="set-shortcuts" style="margin-top:8px"></div>

    <div class="sec-title"><span data-i18n="enhance.nav">Покращення тексту</span><span class="badge-beta" data-i18n="badge.beta">Beta</span></div>
    <div id="screen-enhance">
      <div class="help" id="enh-warn" style="display:none;color:var(--red);margin:0 2px 8px"></div>
      <section>
        <div class="row">
          <div class="body"><div class="label" data-i18n="enhance.enable.label">Увімкнути LLM-стилізацію</div>
            <div class="help" data-i18n="enhance.enable.help">Обробляти кожну диктовку через Ollama</div></div>
          <label class="toggle"><input type="checkbox" id="enh-enabled"><span class="track"></span><span class="knob"></span></label>
        </div>
        <div class="row">
          <div class="body"><div class="label" data-i18n="enhance.style.label">Стиль</div></div>
          <select id="enh-style"></select>
        </div>
        <div class="row">
          <div class="body"><div class="label" data-i18n="enhance.model.label">Модель</div></div>
          <select id="enh-model"></select>
        </div>
      </section>
      <div class="note" id="enh-status"></div>
      <div class="note" data-i18n="enhance.profilesNote"></div>
    </div>
  </div>
</div>

<!-- ═════════ ЗУСТРІЧІ Й ФАЙЛИ ═════════ -->
<div class="view" id="v-meet">
  <header class="vh"><h1 data-i18n="v4.nav.meet">Зустрічі й файли</h1></header>
  <div class="scroll" id="sc-meet">
    <div id="screen-ft">
    <div class="help" id="ft-warn" style="display:none;color:var(--red);margin:0 2px 8px"></div>
    <section class="drop">
      <svg width="28" height="28" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M8 11V3M4.8 6.2 8 3l3.2 3.2M3 12.8h10"/></svg>
      <b data-i18n="v4.ft.drop">Додай аудіо чи відео</b>
      <span class="cap" data-i18n="ft.pick.help">Файли чи тека — тека скануватиметься на медіа</span>
      <button class="primary" id="ft-pick" data-i18n="ft.pick.btn">Вибрати файли…</button>
    </section>

    <section id="ft-queue-sec" style="display:none;margin-top:20px">
      <div class="row">
        <div class="lab"><span id="ft-qstatus" style="font-weight:500"></span></div>
        <div class="ctl"><button class="ghost" id="ft-pause"></button><button class="ghost" id="ft-cancel-all" data-i18n="ft.cancelAll">Скасувати все</button></div>
      </div>
      <div style="padding:0 14px 8px"><div class="pbar"><i id="ft-bar"></i></div></div>
      <div id="ft-qlist"></div>
    </section>
    </div>

    <div class="sec-title" data-i18n="meeting.nav">Запис зустрічі</div>
    <div class="note" style="margin:0 2px 6px" data-i18n="mscreen.intro"></div>
    <section>
      <div class="row"><div class="body"><div class="label" data-hx="showwin">Показувати вікно зустрічі</div>
        <div class="help" data-hx="showwin.h">Острів із текстом, що дописується. Вимкнено — запис іде тихо, текст видно лише в Історії.</div></div>
        <label class="toggle"><input type="checkbox" id="mt-showwin"><span class="track"></span><span class="knob"></span></label></div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="meeting.mic.label">Мій мікрофон</div>
          <div class="help" data-i18n="meeting.mic.help"></div></div>
        <label class="toggle"><input type="checkbox" id="mt-mic"><span class="track"></span><span class="knob"></span></label>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="meeting.save.label">Зберігати текст у файл</div>
          <div class="help" data-i18n="meeting.save.help"></div></div>
        <label class="toggle"><input type="checkbox" id="mt-save"><span class="track"></span><span class="knob"></span></label>
      </div>
    </section>

    <div class="sec-title" data-i18n="v4.recLang">Мова розпізнавання</div>
    <section>
      <div class="row">
        <div class="body"><div class="label" data-i18n="v4.meetings">Зустрічі</div></div>
        <select id="mt-lang"></select>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="v4.files">Файли</div></div>
        <select id="ft-lang"></select>
      </div>
    </section>

    <div class="sec-title" data-i18n="v4.voices">Голоси</div>
    <section>
      <div class="row">
        <div class="body"><div class="label" data-i18n="meeting.source.label">Голоси у зустрічах</div>
          <div class="help" data-i18n="meeting.source.help"></div></div>
        <select id="mt-source"></select>
      </div>
      <div class="row" id="mt-spk-row">
        <div class="body"><div class="label" data-i18n="diar.speakers.label">Скільки голосів</div>
          <div class="help" data-i18n="diar.speakers.help"></div></div>
        <select id="mt-spk" data-step></select>
      </div>
      <div class="row" id="mt-diarmic-row">
        <div class="body"><div class="label" data-i18n="diar.mic.label">Шукати голоси й у мікрофоні</div>
          <div class="help" data-i18n="diar.mic.help"></div></div>
        <label class="toggle"><input type="checkbox" id="mt-diarmic"><span class="track"></span><span class="knob"></span></label>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="ft.diar.label">Голоси у файлах</div>
          <div class="help" data-i18n="ft.diar.help"></div></div>
        <select id="ft-diar"></select>
      </div>
      <div class="row" id="ft-spk-row">
        <div class="body"><div class="label" data-i18n="diar.speakers.label">Скільки голосів</div></div>
        <select id="ft-spk" data-step></select>
      </div>
      <div class="row blk" id="mt-diar-box">
        <div class="help" id="mt-diar-status" style="margin-bottom:8px"></div>
        <button class="ghost" id="mt-diar-install"></button>
      </div>
    </section>

    <div class="sec-title" data-i18n="v4.hints">Підказки для розпізнавання</div>
    <section>
      <div class="row">
        <div class="body"><div class="label" data-i18n="hint.src.label">Звідки брати підказки</div>
          <div class="help" data-i18n="hint.src.help"></div></div>
        <select id="hint-src" data-seg></select>
      </div>
      <div class="row blk" id="hint-own">
        <div class="label" data-i18n="hint.text.label">Про що запис: теми, імена, терміни</div>
        <textarea id="hint-text" style="margin-top:8px"></textarea>
        <div class="plang hintcnt"><div class="meter" id="hint-meter"><i></i></div><span class="count" id="hint-count"></span></div>
        <div class="pbank"><select id="hint-bank"></select><button type="button" class="ghost" id="hint-saveas"></button><button type="button" class="ghost clearbtn" id="hint-del"></button></div>
        <div class="pbank" id="hint-namebar" style="display:none"><input id="hint-name" type="text"><button type="button" class="primary" id="hint-save"></button><button type="button" class="ghost clearbtn" id="hint-cancel"></button></div>
        <div class="help" id="hint-example" style="margin-top:8px" data-i18n="hint.example"></div>
      </div>
    </section>
  </div>
</div>

<!-- ═════════ СИСТЕМА ═════════ -->
<div class="view" id="v-sys">
  <header class="vh"><h1 data-i18n="sec.system">Система</h1></header>
  <div class="scroll" id="sc-sys">
    <div class="sec-title" data-hx="g.general">Загальне</div>
    <section>
      <div class="row"><div class="body"><div class="label" data-i18n="mic.label">Мікрофон</div>
        <div class="help" data-i18n="mic.help"></div></div><select id="mic"></select></div>
      <div class="row"><div class="body"><div class="label" data-i18n="theme.label">Вигляд</div></div><select id="theme" data-seg></select></div>
      <div class="row"><div class="body"><div class="label" data-i18n="applang.label">Мова програми</div>
        <div class="help" data-i18n="applang.help"></div></div><select id="lang"></select></div>
    </section>

    <div class="sec-title" data-hx="g.startup">Запуск</div>
    <section>
      <div class="row"><div class="body"><div class="label" data-i18n="login.label">Запускати при вході в систему</div></div>
        <label class="toggle"><input type="checkbox" id="login"><span class="track"></span><span class="knob"></span></label></div>
    </section>

    <div class="sec-title" data-i18n="v4.perms">Доступи macOS</div>
    <section id="perms"></section>

    <div class="sec-title" data-hx="g.model">Розпізнавання голосів</div>
    <section>
      <div class="row blk" id="ft-diar-box">
          <div class="label" data-i18n="v4.models">Хто говорить у зустрічі</div>
          <div class="help" id="ft-diar-status" style="margin:2px 0 8px"></div>
          <button class="ghost" id="ft-diar-install"></button>
        </div>
    </section>

    <div class="sec-title" data-hx="g.thermal">Тепло Мака</div>
    <section>
      <div class="row"><div class="body"><div class="label"><span data-i18n="thermal.label">Берегти Мак від перегріву</span><span class="sub-k"> · <span data-i18n="v4.meetings">Зустрічі</span></span></div>
          <div class="help" data-i18n="thermal.meetingScope"></div></div>
          <label class="toggle"><input type="checkbox" id="mt-thermal-on"><span class="track"></span><span class="knob"></span></label></div>
      <div class="row"><div class="body"><div class="label"><span data-i18n="thermal.label">Берегти Мак від перегріву</span><span class="sub-k"> · <span data-i18n="v4.files">Файли</span></span></div>
          <div class="help" data-i18n="thermal.filesScope"></div></div>
          <label class="toggle"><input type="checkbox" id="ft-thermal-on"><span class="track"></span><span class="knob"></span></label></div>
      <div class="row" id="thermal-row"><div class="body"><div class="label" data-i18n="thermal.level">Коли робити паузу</div>
          <div class="help" data-i18n="thermal.shared"></div></div><select id="thermal-mode"></select></div>
    </section>

    <div class="sec-title" data-hx="g.keep">Що зберігати</div>
    <section>
      <div class="row">
        <div class="body"><div class="label" data-i18n="save.label">Зберігати записи диктовок</div>
          <div class="help" data-i18n="save.help"></div></div>
        <label class="toggle"><input type="checkbox" id="save"><span class="track"></span><span class="knob"></span></label>
      </div>
      <div class="row" id="keep-row">
        <div class="body"><div class="label" data-i18n="keep.label">Лишати останні</div>
          <div class="help" data-i18n="keep.help"></div></div>
        <select id="keep" data-step></select>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="meeting.keep.label">Лишати записи зустрічей</div>
          <div class="help" data-i18n="meeting.keep.help"></div></div>
        <select id="mt-keep" data-step></select>
      </div>
    </section>

    <div class="sec-title" data-hx="g.folders">Де лежать файли</div>
    <section>
      <div class="row">
        <div class="body"><div class="label" data-i18n="v4.dictRec">Записи диктовок</div>
          <div class="help" id="rec-path"></div></div>
        <button class="ghost" id="open-folder" data-i18n="v4.show">Показати</button>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="v4.meetRec">Записи зустрічей</div>
          <div class="help" id="mt-audio-path"></div></div>
        <button class="ghost" id="mt-audio-open" data-i18n="v4.show">Показати</button>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="v4.texts">Тексти</div>
          <div class="help" id="mt-path"></div></div>
        <div class="ctl"><button class="ghost" id="mt-choose" data-i18n="ft.out.choose">Змінити…</button><button class="ghost" id="mt-reset" data-i18n="ft.out.reset">Типова</button><button class="ghost" id="mt-open" data-i18n="v4.show">Показати</button></div>
      </div>
      <div class="row">
        <div class="body"><div class="label" data-i18n="v4.clear">Очистити старі записи</div>
          <div class="help" data-i18n="v4.clear.help">Видаляє лише аудіозаписи диктовок і зустрічей. Тексти лишаються.</div></div>
        <div class="ctl">
          <select id="clear-days"><option value="30">30 днів</option><option value="90">90 днів</option><option value="365">365 днів</option></select>
          <button class="ghost danger" id="clear-ask" data-i18n="v4.clear.btn">Очистити…</button>
          <span class="confirm" id="clear-confirm"><span class="cap" id="clear-msg"></span><button class="danger" id="clear-yes" data-i18n="v4.clear.yes">Видалити</button><button class="ghost" id="clear-no" data-i18n="form.cancel">Скасувати</button></span>
        </div>
      </div>
    </section>

    <details class="adv" id="adv" style="margin-top:20px">
      <summary><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="m6 3.5 4.5 4.5L6 12.5"/></svg><span data-i18n="v4.adv">Розширені</span><em data-i18n="v4.adv.sub">перегрів, острів транскрипту</em></summary>
      <section>
        <div class="row"><div class="body"><div class="label" data-i18n="meeting.onTop.label">Острів завжди зверху</div>
          <div class="help" data-i18n="meeting.onTop.help"></div></div>
          <label class="toggle"><input type="checkbox" id="mt-ontop"><span class="track"></span><span class="knob"></span></label></div>
        <div class="row"><div class="body"><div class="label" data-i18n="meeting.opacity.label">Прозорість острова</div>
          <div class="help" data-i18n="meeting.opacity.help"></div></div>
          <div class="rrow"><input type="range" id="mt-opacity" min="0" max="100" step="5"><span class="rval" id="mt-opacity-val"></span></div></div>
        <div class="row">
        <div class="body"><div class="label" data-i18n="dataset.label">Зберігати голоси для власного синтезу</div>
          <div class="help" data-i18n="dataset.help"></div></div>
        <label class="toggle"><input type="checkbox" id="dataset"><span class="track"></span><span class="knob"></span></label>
      </div>
        <div class="row" id="dataset-row">
        <div class="body"><div class="label" data-i18n="dataset.folder">Тека датасету</div>
          <div class="help" id="ds-path"></div></div>
        <button class="ghost" id="open-dataset" data-i18n="v4.show">Показати</button>
      </div>
      </section>
    </details>
    <p class="foot cap">Писар · <a id="show-log" data-i18n="v4.log">Показати журнал</a> · <a id="redo-ob" data-i18n="v4.redoOb">Показати вступ</a></p>
  </div>
</div>

<!-- ═════════ ОНБОРДИНГ ═════════ -->
<div class="ob" id="ob1">
  <div class="obc">
    <img class="appimg" id="appicon2" alt="">
    <h1 data-i18n="v4.ob1.t">Писар перетворює ваш голос на текст</h1>
    <p class="lead" data-i18n="v4.ob1.l">Ви говорите, а Писар сам друкує слова там, де ви пишете: у листі, чаті чи документі.</p>
    <p class="lead" data-i18n="v4.ob3.t" style="margin-top:18px;font-weight:600">Якою мовою ви говорите?</p>
    <div class="lgrid" id="ob-langs"></div>
  </div>
  <footer class="obf"><button class="ghost btn" id="ob-skip" data-i18n="v4.skip">Пропустити</button><span class="sp"></span><div class="dots"><i class="on"></i><i></i><i></i></div><button class="pri primary btn" data-go="2" data-i18n="v4.next">Далі</button></footer>
</div>
<div class="ob" id="ob2">
  <div class="obc">
    <h1 data-i18n="v4.obp.t">Дозволи</h1>
    <p class="lead" data-i18n="v4.obp.l">Мак питає про них один раз. Перші два потрібні для диктовки, третій — лише для запису зустрічей.</p>
    <section class="card" id="ob-perms"></section>
  </div>
  <footer class="obf"><button class="ghost btn" data-go="1" data-i18n="v4.back">Назад</button><span class="sp"></span><div class="dots"><i></i><i class="on"></i><i></i></div><button class="pri primary btn" data-go="3" data-i18n="v4.next">Далі</button></footer>
</div>
<div class="ob" id="ob3">
  <div class="obc">
    <h1 data-i18n="v4.ob2.t">Одне натискання — і говоріть</h1>
    <p class="lead" id="ob-hk-lead"></p>
    <div class="kbig big"><span class="kt" data-i18n="v4.hk.key">клавіша</span><kbd id="ob-hk" style="min-width:60px;height:34px;font-size:15px"></kbd></div>
    <div class="try"><span class="cap" data-i18n="v4.ob2.try">Спробуйте тут</span><textarea id="ob-try" data-i18n-ph="v4.ob2.ph" placeholder="Текст з’явиться тут…"></textarea></div>
    <button class="lnk" id="ob-change-hk" data-i18n="v4.ob2.change">Обрати іншу клавішу</button>
  </div>
  <footer class="obf"><button class="ghost btn" data-go="2" data-i18n="v4.back">Назад</button><span class="sp"></span><div class="dots"><i></i><i></i><i class="on"></i></div><button class="pri primary btn" id="ob-done" data-i18n="v4.start">Почати</button></footer>
</div>

</main>
</div>

<script>
let STATE = /*__STATE__*/null;
let view = "hist";

const $ = (id) => document.getElementById(id);
const el = (tag, cls, txt) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (txt !== undefined) n.textContent = txt;
  return n;
};
// Єдиний набір значків (16×16, штрих 1.5, round) — той самий, що в бічній панелі.
const ICO = {
  x: '<path d="M4 4l8 8M12 4l-8 8"/>', plus: '<path d="M8 3.5v9M3.5 8h9"/>', minus: '<path d="M3.5 8h9"/>',
  back: '<path d="m10 3.5L5.5 8l4.5 4.5"/>', chev: '<path d="m6 3.5 4.5 4.5L6 12.5"/>',
  trash: '<path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.6 8.5h5.8l.6-8.5M6.8 7v3.8M9.2 7v3.8"/>',
};
const ico = (k, sz) => '<svg class="ic" width="' + (sz || 16) + '" height="' + (sz || 16) + '" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + ICO[k] + '</svg>';
// кнопка лише зі значком: підпис — у title й aria-label
const iconBtn = (cls, k, label) => { const b = el("button", cls); b.type = "button"; b.innerHTML = ico(k); b.title = label; b.setAttribute("aria-label", label); return b; };
// кнопка «значок + слово»
const textIconBtn = (cls, k, label) => { const b = el("button", cls); b.type = "button"; b.innerHTML = ico(k) + "<span></span>"; b.lastChild.textContent = label; return b; };
// 05.12.2026: drag the window by its empty top strip / page header (the webview
// covers the titlebar, so AppKit never sees those presses on its own).
document.addEventListener("mousedown", (e) => {
  if (e.button !== 0 || e.detail > 1) return;
  const t = e.target;
  if (t.closest("button,a,input,select,textarea,label,[contenteditable],[role=button],.no-drag")) return;
  const inTop = e.clientY <= 40;
  const inHead = !!t.closest(".vh");
  if (inTop || inHead) send("win_drag");
}, true);
function send(action, value){
  const msg = (value === undefined) ? {action} : {action, value};
  window.webkit.messageHandlers.pysarBridge.postMessage(JSON.stringify(msg));
}
function applyAccent(){
  if (STATE.accent) document.documentElement.style.setProperty("--accent", STATE.accent);
}

// ── i18n ────────────────────────────────────────────────────────────────────
// STATE.t is the localized string table (see i18n.py). T() looks a key up with a
// fallback; applyI18n() fills every static [data-i18n] element from it.
function T(key, fallback){
  const v = STATE.t && STATE.t[key];
  return (v === undefined || v === null) ? (fallback !== undefined ? fallback : key) : v;
}
function applyI18n(){
  document.querySelectorAll("[data-i18n]").forEach(n => {
    const v = STATE.t && STATE.t[n.getAttribute("data-i18n")];
    if (v !== undefined && v !== null) n.textContent = v;
  });
  // Select options are built once but their labels are localized — relabel by
  // value so a live language switch updates them too.
  const keep = $("keep");
  if (keep) [...keep.options].forEach(o => {
    o.textContent = o.value + " " + T("keep.unit", "записів");
  });
  const theme = $("theme"), TH = {auto:"theme.auto", light:"theme.light", dark:"theme.dark"};
  if (theme) [...theme.options].forEach(o => { o.textContent = T(TH[o.value], {auto:"Автоматично", light:"Світла", dark:"Темна"}[o.value]); });
  const dm = $("dictmode"), DM = {batch:"dict.batch", streaming:"dict.streaming"};
  if (dm) [...dm.options].forEach(o => { o.textContent = T(DM[o.value], {batch:"Звичайний", streaming:"Пришвидшений (по реченнях)"}[o.value]); });
  const mtl = $("mt-lang");  // only the "inherit" option (value "") is localized
  if (mtl) [...mtl.options].forEach(o => {
    if (o.value === "") o.textContent = T("meeting.lang.inherit", "Same as dictation");
  });
  const mts = $("mt-source"), MTS = {
    off: T("meeting.source.off", "Off"), fast: T("meeting.source.fast", "Fast"),
    smart: T("meeting.source.smart", "Smart"),
    split: T("meeting.source.split", "Split by voice after recording"),
  };
  const ftd = $("ft-diar"), FTD = {
    off: T("ft.diar.off", "Off"), split: T("ft.diar.split", "Split speakers"),
  };
  const cd = $("clear-days");
  if (cd) [...cd.options].forEach(o => { o.textContent = T("v4.clear.days", "{n} days").replace("{n}", o.value); });
  if (ftd) [...ftd.options].forEach(o => { o.textContent = FTD[o.value] ?? o.textContent; });
  if (mts) [...mts.options].forEach(o => { o.textContent = MTS[o.value] ?? o.textContent; });
  const hSrc = $("hint-src");
  if (hSrc) [...hSrc.options].forEach(o => { o.textContent = T(o.value === "own" ? "hint.src.own" : "hint.src.profiles", o.textContent); });
  const hTxt = $("hint-text");
  if (hTxt) hTxt.placeholder = T("hint.text.ph", "");
}

// ── Static general controls (built once) ───────────────────────────────────
(function(){
  const sel = $("mic");
  const mk = (label, val, cur) => {
    const o = document.createElement("option");
    o.textContent = label; o.value = val;
    if (val === cur) o.selected = true;
    return o;
  };
  const cur = STATE.current_mic || "";
  sel.appendChild(mk("Default", "", cur));
  (STATE.mics || []).forEach(name => sel.appendChild(mk(name, name, cur)));
  sel.addEventListener("change", () => send("set_mic", sel.value || null));

  const keep = $("keep");
  (STATE.keep_last_options || [5,10,20]).forEach(n => {
    const o = document.createElement("option");
    o.textContent = n + " " + T("keep.unit", "записів"); o.value = String(n);
    if (n === STATE.keep_last) o.selected = true;
    keep.appendChild(o);
  });
  keep.addEventListener("change", () => send("set_keep", parseInt(keep.value, 10)));

  const save = $("save"), keepRow = $("keep-row");
  const sync = () => keepRow.classList.toggle("disabled", !save.checked);
  save.checked = !!STATE.save_recordings; sync();
  save.addEventListener("change", () => { sync(); send("set_save", save.checked); });

  const login = $("login");
  login.checked = !!STATE.launch_at_login;
  login.addEventListener("change", () => send("set_login", login.checked));

  const theme = $("theme");
  [["auto",T("theme.auto","Automatic")],["light",T("theme.light","Light")],
   ["dark",T("theme.dark","Dark")]].forEach(([val,label]) => {
    const o = document.createElement("option");
    o.value = val; o.textContent = label;
    if (val === (STATE.ui_theme || "auto")) o.selected = true;
    theme.appendChild(o);
  });
  theme.addEventListener("change", () => send("set_theme", theme.value));

  const lang = $("lang");
  [["uk","Українська"],["en","English"]].forEach(([val,label]) => {
    const o = document.createElement("option");
    o.value = val; o.textContent = label;
    if (val === (STATE.ui_lang || "uk")) o.selected = true;
    lang.appendChild(o);
  });
  lang.addEventListener("change", () => send("set_lang", lang.value));

  const dictmode = $("dictmode");
  [["batch",T("dict.batch","Batch")],["streaming",T("dict.streaming","Streaming")]]
    .forEach(([val,label]) => {
    const o = document.createElement("option");
    o.value = val; o.textContent = label;
    if (val === (STATE.dictation_mode || "batch")) o.selected = true;
    dictmode.appendChild(o);
  });
  dictmode.addEventListener("change", () => send("set_dictation_mode", dictmode.value));

  const sndOn = $("snd-on"), sndVol = $("snd-vol"), sndRow = $("snd-vol-row");
  [["quiet",T("snd.quiet","Тихо")],["normal",T("snd.normal","Звичайно")]].forEach(([val,label]) => {
    const o = document.createElement("option");
    o.value = val; o.textContent = label;
    if (val === (STATE.sound_cues_volume || "normal")) o.selected = true;
    sndVol.appendChild(o);
  });
  const sndMeet = $("snd-meet"), whispOn = $("whisp-on");
  const sndSync = () => sndRow.classList.toggle("disabled", !(sndOn.checked || sndMeet.checked));
  sndOn.checked = STATE.sound_cues !== false; sndSync();
  sndOn.addEventListener("change", () => { STATE.sound_cues = sndOn.checked; sndSync(); send("set_sound_cues", sndOn.checked); });
  sndMeet.checked = STATE.sound_cues_meeting !== false; sndSync();
  sndMeet.addEventListener("change", () => { STATE.sound_cues_meeting = sndMeet.checked; sndSync(); send("set_sound_cues_meeting", sndMeet.checked); });
  whispOn.checked = STATE.whisper_mode === true;
  whispOn.addEventListener("change", () => { STATE.whisper_mode = whispOn.checked; send("set_whisper_mode", whispOn.checked); });
  sndVol.addEventListener("change", () => { STATE.sound_cues_volume = sndVol.value; send("set_sound_cues_volume", sndVol.value); });

  $("rec-path").textContent = STATE.recordings_dir || "";
  $("open-folder").addEventListener("click", () => send("open_folder"));

  const ds = $("dataset"), dsRow = $("dataset-row");
  const dsSync = () => dsRow.classList.toggle("disabled", !ds.checked);
  ds.checked = !!STATE.tts_dataset; dsSync();
  ds.addEventListener("change", () => { dsSync(); send("set_dataset", ds.checked); });
  // Show how much corpus is banked — collecting for a voice model runs for
  // weeks, and a silent toggle is one you stop trusting.
  const st = STATE.dataset_stats || {clips: 0, hours: 0};
  $("ds-path").textContent = (STATE.dataset_dir || "") +
    "  ·  " + st.clips + " " + T("dataset.clips", "clips") +
    ", " + st.hours + " " + T("dataset.hours", "h");
  $("open-dataset").addEventListener("click", () => send("open_dataset_folder"));

  // ── Enhance (post-dictation LLM styling) controls ─────────────────────────
  const enhEnabled = $("enh-enabled");
  enhEnabled.checked = !!STATE.enhance_enabled;
  enhEnabled.addEventListener("change", () => send("set_enhance_enabled", enhEnabled.checked));

  const enhStyle = $("enh-style");
  const styleOpt = (value, label) => {
    const o = document.createElement("option");
    o.value = value; o.textContent = label;
    if (value === (STATE.enhance_style || "custom")) o.selected = true;
    enhStyle.appendChild(o);
  };
  styleOpt("custom", T("enhance.style.custom", "My style (profiles)"));
  (STATE.enhance_styles || []).forEach(p =>
    styleOpt(p.key, STATE.ui_lang === "uk" ? p.name_uk : (p.name_en || p.name_uk)));
  enhStyle.addEventListener("change", () => send("set_enhance_style", enhStyle.value));

  const enhModel = $("enh-model");
  const enhModels = (STATE.enhance_status && STATE.enhance_status.models) || [];
  const savedModel = STATE.enhance_model || "";
  if (savedModel && !enhModels.includes(savedModel)) enhModels.unshift(savedModel);
  enhModels.forEach(m => {
    const o = document.createElement("option");
    o.value = m; o.textContent = m;
    if (m === savedModel) o.selected = true;
    enhModel.appendChild(o);
  });
  if (!enhModels.length) {
    const o = document.createElement("option");
    o.value = ""; o.textContent = T("enhance.model.none", "No models — is Ollama running?");
    o.disabled = true; o.selected = true;
    enhModel.appendChild(o);
  }
  enhModel.addEventListener("change", () => send("set_enhance_model", enhModel.value));

  const enhStatus = $("enh-status");
  enhStatus.textContent = (STATE.enhance_status && STATE.enhance_status.alive)
    ? T("enhance.status.ok", "Ollama is running")
    : T("enhance.status.down", "Ollama not found — install/start it (e.g. via KobzarAI)");

  // Enhance only runs in batch mode (streaming types live, can't rewrite after
  // the fact) — say so loudly, or the toggle looks silently broken.
  const enhWarn = $("enh-warn");
  if (STATE.dictation_mode === "streaming") {
    enhWarn.style.display = "block";
    enhWarn.textContent = T("enhance.streamingWarn",
      "Works only in regular (batch) dictation mode — streaming is currently on.");
  }

  // ── Transcribe-everything (meeting) controls ──────────────────────────────
  const mtMic = $("mt-mic");
  mtMic.checked = STATE.meeting_capture_mic !== false;
  mtMic.addEventListener("change", () => send("set_meeting_mic", mtMic.checked));

  const mtTop = $("mt-ontop");
  mtTop.checked = !!STATE.meeting_on_top;
  mtTop.addEventListener("change", () => send("set_meeting_on_top", mtTop.checked));

  const mtSave = $("mt-save");
  mtSave.checked = STATE.meeting_save_file !== false;
  mtSave.addEventListener("change", () => send("set_meeting_save", mtSave.checked));

  // Meeting-recording rotation. Same shape as the dictation "Keep last" picker,
  // with one extra option: 0 = keep everything, because a phone call happens once.
  const mtKeep = $("mt-keep");
  (STATE.meeting_keep_options || []).forEach(n => {
    const o = document.createElement("option");
    o.value = String(n);
    o.textContent = n > 0 ? n + " " + T("meeting.keep.unit", "meetings")
                          : T("meeting.keep.all", "All (never delete)");
    if (n === STATE.meeting_keep_last) o.selected = true;
    mtKeep.appendChild(o);
  });
  mtKeep.addEventListener("change", () => send("set_meeting_keep", parseInt(mtKeep.value, 10)));

  const mtShow = $("mt-showwin");
  mtShow.checked = STATE.meeting_hidden !== true;
  mtShow.addEventListener("change", () => send("set_meeting_hidden", !mtShow.checked));

  const mtOpacity = $("mt-opacity");
  const mtOpacityVal = $("mt-opacity-val");
  // The slider shows/sends TRANSPARENCY (0% = solid panel, 100% = full glass), which
  // reads naturally against its label. Storage keeps the inverse — backing
  // "solidity" — since that's what the AppKit tint layer paints directly.
  const _solidity = STATE.meeting_island_opacity != null ? STATE.meeting_island_opacity : 0.92;
  const _opPct = Math.round((1 - _solidity) * 100);
  mtOpacity.value = String(_opPct);
  mtOpacityVal.textContent = _opPct + "%";
  mtOpacity.addEventListener("input", () => {
    mtOpacityVal.textContent = mtOpacity.value + "%";
    send("set_meeting_opacity", 1 - Number(mtOpacity.value) / 100);
  });

  // Transcript output folder — one setting, wired from both screens that write
  // there ("transcribe everything" and file transcription).
  for (const p of ["mt", "ft"]) {
    const o = $(p + "-open"), c = $(p + "-choose"), r = $(p + "-reset");
    if (o) o.addEventListener("click", () => send("open_transcripts_folder"));
    if (c) c.addEventListener("click", () => send("choose_transcripts_folder"));
    if (r) r.addEventListener("click", () => send("reset_transcripts_folder"));
  }

  // Meeting AUDIO folder (the WAV recordings) — deliberately separate from the
  // transcripts folder above: "Save transcript to file" writes Markdown text,
  // this opens the raw mic/system-audio recovery buffer (meetings/), which is
  // what the "Keep meeting recordings" rotation above actually prunes.
  $("mt-audio-path").textContent = STATE.meetings_dir || "";
  $("mt-audio-open").addEventListener("click", () => send("open_meetings_folder"));

  const mtLang = $("mt-lang");
  const inheritOpt = document.createElement("option");
  inheritOpt.value = ""; inheritOpt.textContent = T("meeting.lang.inherit", "Same as dictation");
  if (!STATE.meeting_mode) inheritOpt.selected = true;
  mtLang.appendChild(inheritOpt);
  (STATE.meeting_modes || []).forEach(m => {
    const o = document.createElement("option");
    o.value = m.value; o.textContent = m.label;
    if (m.value === STATE.meeting_mode) o.selected = true;
    mtLang.appendChild(o);
  });
  mtLang.addEventListener("change", () => send("set_meeting_lang", mtLang.value || null));

  const diarReady = () => !!(STATE.diar_status && STATE.diar_status.ready);
  // ── ОДИН список замість двох сутностей (06.09.2026, рішення автора) ────────
  // Було: зверху «Розмежування мовців», знизу окремий перемикач «Розділяти
  // спікерів» — дві ручки на одне питання «хто говорить», і людина не розуміла,
  // що з чим поєднувати. Тепер це одна шкала глибини: без розмітки → канали →
  // канали + голоси. «Швидко (за гучністю)» прибрано з вибору як свідомо гірший
  // режим, але значення лишається робочим для тих, у кого воно вже збережене.
  const mtSource = $("mt-source");
  const srcValue = () => {
    if (STATE.meeting_diarize) return "split";
    return (STATE.meeting_source_mode || "off") === "off" ? "off" : "smart";
  };
  [["off", T("meeting.source.off", "Off")],
   ["smart", T("meeting.source.smart", "Smart")],
   ["split", T("meeting.source.split", "Split by voice after recording")]].forEach(([val, label]) => {
    const o = document.createElement("option");
    o.value = val; o.textContent = label;
    if (val === srcValue()) o.selected = true;
    mtSource.appendChild(o);
  });
  mtSource.addEventListener("change", () => {
    const v = mtSource.value;
    // 🔴 06.09.2026: STATE оновлюємо ОДРАЗУ, ще до send(). renderDiar() нижче
    // перечитує саме STATE і перезаписує .value, а бек на ці дії стан назад НЕ
    // пушить — тож без цих двох рядків список стрибав назад тієї ж миті й
    // виглядав захардкодженим: людина обирає, а воно не перемикається.
    STATE.meeting_source_mode = v === "off" ? "off" : "smart";
    STATE.meeting_diarize = (v === "split");
    send("set_meeting_source_mode", STATE.meeting_source_mode);
    send("set_meeting_diarize", STATE.meeting_diarize);
    // Моделі тягнемо саме тут — у момент, коли людина ОБИРАЄ режим, а не в
    // інсталяторі: більшість користувачів диктує й ніколи цього не торкнеться.
    if (v === "split" && !diarReady() && !STATE.diar_busy) send("diar_install");
    if (window.renderDiar) window.renderDiar();
  });

  // ── Розділення спікерів усередині каналу (прохід після Стоп) ──────────────
  // Той самий стан показують двоє екранів (зустрічі й транскрибація файлів) —
  // рушій і моделі спільні, тож і кнопка докачки одна на обидва.
  const ftDiar = $("ft-diar");
  [["off", T("ft.diar.off", "Off")],
   ["split", T("ft.diar.split", "Split speakers after transcription")]].forEach(([val, label]) => {
    const o = document.createElement("option");
    o.value = val; o.textContent = label;
    if (val === (STATE.ft_diarize ? "split" : "off")) o.selected = true;
    ftDiar.appendChild(o);
  });
  ftDiar.addEventListener("change", () => {
    const on = ftDiar.value === "split";
    STATE.ft_diarize = on;  // те саме, що й вище: інакше renderDiar відкотить вибір
    send("set_ft_diarize", on);
    if (on && !diarReady() && !STATE.diar_busy) send("diar_install");
    if (window.renderDiar) window.renderDiar();
  });
  // ── Скільки голосів (одне значення на обидва екрани) ──────────────────────
  // Рушій рахує кластери сам, і на поганому звуці помиляється саме в кількості.
  // Людина, яка була в кімнаті, це число ЗНАЄ — і це найдешевша підказка, яку
  // вона може дати. 0 = «рахуй сам» (як було).
  const spk = ["mt", "ft"].map(pfx => $(pfx + "-spk"));
  spk.forEach(sel => {
    const auto = document.createElement("option");
    auto.value = "0"; auto.textContent = T("diar.speakers.auto", "Auto");
    sel.appendChild(auto);
    for (let n = 2; n <= 12; n++) {
      const o = document.createElement("option");
      o.value = String(n); o.textContent = String(n);
      sel.appendChild(o);
    }
    sel.value = String(STATE.diar_speakers || 0);
    sel.addEventListener("change", () => {
      STATE.diar_speakers = parseInt(sel.value, 10) || 0;
      send("set_diar_speakers", STATE.diar_speakers);
      if (window.renderDiar) window.renderDiar();
    });
  });
  // ── Берегти мак ───────────────────────────────────────────────────────────
  // Числа в підписах стоять свідомо: «бережно/звичайно» без градусів нічого не
  // каже людині, яка вже бачила 105° на своєму маку.
  // Поріг ОДИН на застосунок, а вмикачів два — зустрічі й файли окремо. Тому
  // обидва списки редагують те саме значення й синхронізуються між собою: два
  // різні пороги на одному екрані читалися б як два різні сторожі.
  const thSel = ["thermal-mode"].map($).filter(Boolean);
  thSel.forEach(sel => {
    [["off",    T("thermal.off", "Off")],
     ["gentle", T("thermal.gentle", "Gentle — pause at 88°")],
     ["normal", T("thermal.normal", "Normal — pause at 95°")],
     ["hot",    T("thermal.hot", "To the limit — pause at 101°")]].forEach(([val, label]) => {
      const o = document.createElement("option");
      o.value = val; o.textContent = label;
      sel.appendChild(o);
    });
    sel.value = STATE.thermal_mode || "normal";
    sel.addEventListener("change", () => {
      // STATE — перед send(), інакше наступний перемальовок відкотить вибір
      // і список виглядатиме захардкодженим (те саме, що ловили 06.09.2026).
      STATE.thermal_mode = sel.value;
      send("set_thermal_mode", sel.value);
      if (window.renderDiar) window.renderDiar();
    });
  });
  [["mt-thermal-on", "thermal_meeting", "set_thermal_meeting"],
   ["ft-thermal-on", "thermal_ft",      "set_thermal_ft"]].forEach(([id, key, msg]) => {
    const box = $(id);
    if (!box) return;
    box.checked = STATE[key] !== false;
    box.addEventListener("change", () => {
      STATE[key] = box.checked;
      send(msg, box.checked);
      if (window.renderDiar) window.renderDiar();
    });
  });
  // Дефолт тут ВИМКНЕНО, тому перевірка на === true, а не !== false.
  const diarMic = $("mt-diarmic");
  if (diarMic) {
    diarMic.checked = STATE.diar_mic === true;
    diarMic.addEventListener("change", () => {
      STATE.diar_mic = diarMic.checked;
      send("set_diar_mic", diarMic.checked);
    });
  }
  $("mt-diar-install").addEventListener("click", () => send("diar_install"));
  $("ft-diar-install").addEventListener("click", () => send("diar_install"));
  window.renderDiar = function(){
    const st = STATE.diar_status || {}, busy = !!STATE.diar_busy;
    mtSource.value = srcValue();
    ftDiar.value = STATE.ft_diarize ? "split" : "off";
    // Ряд «скільки голосів» показуємо лише там, де розділення справді ввімкнене:
    // порожня ручка на вимкненому режимі — це та сама плутанина, за яку 06.09
    // прилетіло за два «розділення» на одному екрані.
    spk.forEach(sel => { sel.value = String(STATE.diar_speakers || 0); });
    thSel.forEach(sel => { sel.value = STATE.thermal_mode || "normal"; });
    // Поріг ховаємо, коли сторожа на цій ділянці вимкнено: ручка, яка ні на що
    // не впливає, — це те саме, за що прилітало 06.09 за два «розділення».
    [["mt", STATE.thermal_meeting !== false], ["ft", STATE.thermal_ft !== false]]
      .forEach(([pfx, on]) => { const box = $(pfx + "-thermal-on"); if (box) box.checked = on; });
    const thRow = $("thermal-row");
    if (thRow) thRow.style.display = (STATE.thermal_meeting !== false || STATE.thermal_ft !== false) ? "" : "none";
    const spkRow = (pfx, on) => {
      const r = $(pfx + "-spk-row");
      if (r) r.style.display = on ? "" : "none";
    };
    spkRow("mt", !!STATE.meeting_diarize);
    const dmRow = $("mt-diarmic-row");
    if (dmRow) dmRow.style.display = STATE.meeting_diarize ? "" : "none";
    if (diarMic) diarMic.checked = STATE.diar_mic === true;
    spkRow("ft", !!STATE.ft_diarize);
    const mb = st.download_mb || 110;
    const line = busy ? (STATE.diar_progress || T("diar.working", "Завантажую…"))
      : st.ready ? T("diar.ready", "Розпізнавання голосів готове")
      : (STATE.diar_progress || T("diar.need", "").replace("{mb}", mb));
    ["mt", "ft"].forEach(pfx => {
      $(pfx + "-diar-status").textContent = line;
      const btn = $(pfx + "-diar-install");
      btn.textContent = busy ? T("diar.working", "Завантажую…")
                             : T("diar.install", "Download").replace("{mb}", mb);
      btn.disabled = busy;
      btn.style.display = st.ready ? "none" : "";
    });
  };
  window.renderDiar();

  // ── Підказки для розпізнавання: ОДИН блок на зустрічі й файли ─────────────
  // Бекенд тримає два набори ключів (meeting_prompt[_source], ft_prompt[_source]),
  // але розв'язує їх однаково: непорожній власний текст виграє, інакше — профілі
  // диктовки. Тому UI показує одне поле й пише в обидва набори. Міграція: старі
  // ключі лише читаємо; нічого не переписуємо, доки людина сама не змінить.
  const hintSrc = $("hint-src"), hintText = $("hint-text");
  const MT_BUDGET = STATE.token_budget || 224;
  const estMt = (t) => t ? Math.max(1, Math.round(t.length / 3)) : 0;
  const legacy = (() => {
    const mTxt = (STATE.meeting_prompt || "").trim(), fTxt = (STATE.ft_prompt || "").trim();
    const mOwn = (STATE.meeting_prompt_source || "custom") === "custom" && !!mTxt;
    const fOwn = (STATE.ft_prompt_source || "auto") === "custom" && !!fTxt;
    return {own: mOwn || fOwn, text: mOwn ? mTxt : (fOwn ? fTxt : (mTxt || fTxt)),
            other: (mOwn && fOwn && mTxt !== fTxt) ? fTxt : ""};
  })();
  hintText.placeholder = T("hint.text.ph", "");
  hintText.value = legacy.text;
  [["profiles", T("hint.src.profiles", "Як у профілі диктовки")], ["own", T("hint.src.own", "Свій опис")]].forEach(([val, label]) => {
    const o = document.createElement("option"); o.value = val; o.textContent = label;
    if (val === (legacy.own ? "own" : "profiles")) o.selected = true;
    hintSrc.appendChild(o);
  });
  const hintMeter = $("hint-meter"), hintBar = hintMeter.firstElementChild, hintCount = $("hint-count");
  const refreshHint = () => {
    const used = estMt(hintText.value || ""), over = used > MT_BUDGET;
    hintBar.style.width = Math.min(100, used / MT_BUDGET * 100) + "%";
    hintMeter.classList.toggle("over", over);
    hintCount.textContent = over ? T("hint.count.over", "Забагато: зайве розпізнавання не врахує")
      : T("hint.count", "Заповнено {p}% · ще вміститься близько {w} слів")
          .replace("{p}", Math.round(used / MT_BUDGET * 100))
          .replace("{w}", Math.max(0, Math.floor((MT_BUDGET - used) * 3 / 7)));
  };
  // порожній власний опис = профілі (так і працює бекенд), тож у «custom» шлемо лише непорожнє
  const commitHint = () => {
    const own = hintSrc.value === "own", txt = (hintText.value || "").trim(), eff = own && !!txt;
    send("set_meeting_prompt", txt); send("set_ft_prompt", txt);
    send("set_meeting_prompt_source", eff ? "custom" : "profiles");
    send("set_ft_prompt_source", eff ? "custom" : "auto");
    STATE.meeting_prompt = txt; STATE.ft_prompt = txt;
    if (legacy.other) {  // старий окремий текст файлів не губимо: кладемо до збережених описів
      const name = T("hint.legacyName", "Раніше для файлів"), text = legacy.other; legacy.other = "";
      STATE.saved_prompts = (STATE.saved_prompts || []).filter(p => p.name !== name);
      STATE.saved_prompts.push({name, text}); send("save_prompt", {name, text}); rebuildBank();
    }
  };
  const applyHintSrc = () => {
    $("hint-own").style.display = hintSrc.value === "own" ? "" : "none";
  };
  hintText.addEventListener("input", () => { refreshHint(); });
  hintText.addEventListener("change", commitHint);
  hintSrc.addEventListener("change", () => { commitHint(); applyHintSrc(); });
  refreshHint(); applyHintSrc();

  // Збережені описи: один випадний список, «Зберегти як…» і значок «Видалити».
  const bankSel = $("hint-bank"), bankDel = $("hint-del"), saveAs = $("hint-saveas");
  const nameBar = $("hint-namebar"), nameIn = $("hint-name");
  saveAs.textContent = T("hint.saveas", "Зберегти як…");
  bankDel.innerHTML = ico("trash"); bankDel.title = T("hint.del", "Видалити збережений опис"); bankDel.setAttribute("aria-label", bankDel.title);
  nameIn.placeholder = T("hint.name.ph", "Назва опису");
  $("hint-save").textContent = T("hint.save", "Зберегти");
  const cancelB = $("hint-cancel"); cancelB.innerHTML = ico("x"); cancelB.title = T("hint.cancel", "Скасувати"); cancelB.setAttribute("aria-label", cancelB.title);
  function rebuildBank(){
    const keep = bankSel.value;
    bankSel.innerHTML = "";
    const ph = document.createElement("option");
    ph.value = ""; ph.textContent = T("hint.bank.ph", "Збережені описи…");
    bankSel.appendChild(ph);
    (STATE.saved_prompts || []).forEach(p => {
      const o = document.createElement("option");
      o.value = p.name; o.textContent = p.name; o.title = p.text;
      if (p.name === keep) o.selected = true;
      bankSel.appendChild(o);
    });
    bankDel.disabled = !bankSel.value;
  }
  rebuildBank();
  bankSel.addEventListener("change", () => {
    bankDel.disabled = !bankSel.value;
    const p = (STATE.saved_prompts || []).find(x => x.name === bankSel.value);
    if (!p) return;
    hintText.value = p.text; refreshHint(); commitHint();
  });
  saveAs.addEventListener("click", () => {
    if (!(hintText.value || "").trim()) { hintText.focus(); return; }
    nameBar.style.display = ""; nameIn.value = bankSel.value || ""; nameIn.focus();
  });
  cancelB.addEventListener("click", () => { nameBar.style.display = "none"; });
  const doSave = () => {
    const text = (hintText.value || "").trim();
    if (!text) return;
    // без назви — беремо перші слова, щоб збереження лишалось в один клік
    const name = (nameIn.value || "").trim() || text.split(/\s+/).slice(0, 4).join(" ").slice(0, 40);
    STATE.saved_prompts = (STATE.saved_prompts || []).filter(p => p.name !== name);
    STATE.saved_prompts.push({name, text});
    send("save_prompt", {name, text});
    bankSel.value = ""; rebuildBank(); bankSel.value = name; bankDel.disabled = false;
    nameBar.style.display = "none";
  };
  $("hint-save").addEventListener("click", doSave);
  nameIn.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); doSave(); } if (e.key === "Escape") nameBar.style.display = "none"; });
  bankDel.addEventListener("click", () => {
    const name = bankSel.value;
    if (!name) return;
    STATE.saved_prompts = (STATE.saved_prompts || []).filter(p => p.name !== name);
    send("delete_prompt", name);
    bankSel.value = ""; rebuildBank();
  });

  // ── File-transcription controls (static part; live status → renderFt) ─────
  const ftLang = $("ft-lang");
  (STATE.meeting_modes || []).forEach(m => {
    const o = document.createElement("option");
    o.value = m.value; o.textContent = m.label;
    if (m.value === STATE.ft_lang) o.selected = true;
    ftLang.appendChild(o);
  });
  ftLang.addEventListener("change", () => send("set_ft_lang", ftLang.value));
  $("ft-pick").addEventListener("click", () => send("ft_pick_files"));
  $("ft-pause").addEventListener("click", () => send("ft_pause"));
  $("ft-cancel-all").addEventListener("click", () => send("ft_cancel_all"));
  // Queue rows are rebuilt on every state push — one delegated listener
  // instead of re-wiring per-row buttons after each render.
  $("ft-qlist").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-ft-act]");
    if (!btn) return;
    e.preventDefault();
    send(btn.dataset.ftAct, Number(btn.dataset.ftId));
  });

  // Capture the dictation toggle: ask Python to record the next keypress. The
  // kbd label and the language rows are refreshed by renderHotkeys() once the
  // new binding lands (state push). The button is built once → wire it here.
  $("hk-toggle-btn").addEventListener("click", () => {
    $("hk-toggle").textContent = T("hotkey.press", "Press keys…");
    send("capture_hotkey", "__toggle__");
  });

  $("copy-ai").addEventListener("click", () => {
    // Carry the picked language so the copy never depends on set_lang round-tripping.
    send("copy_ai_prompt", $("lang").value || STATE.ui_lang || "uk");
    flash(T("copyai.done", "Prompt copied to clipboard."));
  });

  const panel = $("import-panel"), ta = $("import-text");
  const conflictBox = $("import-conflict"), conflictMsg = $("import-conflict-msg");
  const closeImportPanel = () => {
    panel.hidden = true; ta.value = ""; conflictBox.hidden = true;
  };
  window._closeImportPanel = closeImportPanel;
  window._showImportConflict = (c) => {
    const names = (c.names || []).join(", ");
    conflictMsg.textContent = T("import.conflict.msg",
      "These profiles already exist and will be overwritten: {names}").replace("{names}", names);
    conflictBox.hidden = false;
  };
  window._hideImportConflict = () => { conflictBox.hidden = true; };
  $("import-toggle").addEventListener("click", () => {
    panel.hidden = !panel.hidden; if (!panel.hidden) ta.focus();
  });
  $("import-cancel").addEventListener("click", closeImportPanel);
  $("import-do").addEventListener("click", () => {
    const t = ta.value.trim(); if (!t) return;
    conflictBox.hidden = true;
    send("import_profiles", {text: t, force: false});
  });
  $("import-conflict-cancel").addEventListener("click", () => { conflictBox.hidden = true; });
  $("import-conflict-overwrite").addEventListener("click", () => {
    const t = ta.value.trim(); if (!t) return;
    send("import_profiles", {text: t, force: true});
  });
})();

// ── Profiles (re-rendered on every state push) ─────────────────────────────
const LANGS = {auto:"Будь-яка мова", uk:"Українська", en:"English", ru:"Русский", es:"Español",
  de:"Deutsch", fr:"Français", it:"Italiano", pt:"Português", nl:"Nederlands",
  pl:"Polski", ja:"日本語", zh:"中文", ko:"한국어", tr:"Türkçe", th:"ไทย",
  vi:"Tiếng Việt", ar:"العربية"};
const ALL_LANGS = Object.keys(LANGS);  // editor offers every language we decode
const est = (t) => t ? Math.max(1, Math.round(t.length / 3)) : 0;  // ~ profiles.estimate_tokens
const langLabel = (c) => LANGS[c] || c.toUpperCase();

let flashTimer = null;
function flash(msg){
  const n = $("notice"); n.textContent = msg;
  clearTimeout(flashTimer); flashTimer = setTimeout(() => { n.textContent = ""; }, 3500);
}

function renderProfiles(){
  const root = $("groups"); root.innerHTML = "";
  const profiles = STATE.profiles || [];
  const active = STATE.active_profiles || {};
  const isOn = (lang, name) => (active[lang] || []).includes(name);
  const BUDGET = STATE.token_budget || 224;

  const langs = [...new Set(profiles.map(p => p.language || "uk"))];
  const cur = STATE.current_lang;
  langs.sort((a, b) => (a === cur ? -1 : b === cur ? 1 : a.localeCompare(b)));
  if (langs.length === 0) langs.push(cur || "uk");
  const langOptions = ALL_LANGS;  // create a profile in any language → its group appears

  $("prof-sub").textContent = T("prof.count", "Profiles: {n}").replace("{n}", profiles.length);
  labelProfilePage();
  $("prof-open-l").textContent = T("prof.rowTitle", "Профілі ({n})").replace("{n}", profiles.length);

  langs.forEach(lang => {
    const g = el("div", "pgroup");
    const head = el("div", "plang");
    head.appendChild(el("span", "name", langLabel(lang)));
    const meter = el("div", "meter"); const bar = el("i"); meter.appendChild(bar);
    head.appendChild(meter);
    const count = el("span", "count"); head.appendChild(count);
    g.appendChild(head);

    const sec = el("section"); sec.style.marginBottom = "4px";
    const rows = profiles.filter(p => (p.language || "uk") === lang);

    const refreshMeter = () => {
      let used = 0;
      rows.forEach(p => { if (isOn(lang, p.name)) used += est(p.prompt || ""); });
      bar.style.width = Math.min(100, used / BUDGET * 100) + "%";
      meter.classList.toggle("over", used > BUDGET);
      count.textContent = T("prof.used", "{u} з {b} слів-підказок").replace("{u}", used).replace("{b}", BUDGET);
    };

    rows.forEach(p => {
      const row = el("div", "prow");
      const tog = el("label", "toggle");
      const cb = el("input"); cb.type = "checkbox"; cb.checked = isOn(lang, p.name);
      tog.appendChild(cb); tog.appendChild(el("span", "track")); tog.appendChild(el("span", "knob"));
      const name = el("span", "pname" + (cb.checked ? "" : " off"), p.name);
      cb.addEventListener("change", () => {
        const arr = active[lang] || (active[lang] = []);
        if (cb.checked && !arr.includes(p.name)) arr.push(p.name);
        if (!cb.checked) { const i = arr.indexOf(p.name); if (i >= 0) arr.splice(i, 1); }
        name.classList.toggle("off", !cb.checked);
        refreshMeter();
        // lang comes from this row's group, not re-derived from the name alone —
        // the same name can exist once per language (a uk "Я" and a ru "Я").
        send("toggle_profile", {name: p.name, language: lang, active: cb.checked});
      });
      const edit = el("button", "iconbtn ghost", T("prow.edit", "Edit"));
      edit.addEventListener("click", () => openForm(sec, row, lang, langOptions, p));
      // Two-step delete: WKWebView blocks window.confirm(), so confirm inline.
      const del = el("button", "iconbtn danger", T("prow.delete", "Delete"));
      let armed = false, armTimer = null;
      del.addEventListener("click", () => {
        if (!armed) {
          armed = true; del.textContent = T("prow.confirm", "Confirm?");
          armTimer = setTimeout(() => { armed = false; del.textContent = T("prow.delete", "Delete"); }, 2500);
          return;
        }
        clearTimeout(armTimer);
        send("delete_profile", {name: p.name, language: lang});  // Python persists, then pushes fresh state
      });
      row.appendChild(tog); row.appendChild(name); row.appendChild(edit); row.appendChild(del);
      sec.appendChild(row);
    });

    g.appendChild(sec);
    const add = textIconBtn("addbtn ghost", "plus", T("prow.add", "+ Add profile").replace(/^\+\s*/, ""));
    add.addEventListener("click", () => openForm(sec, null, lang, langOptions, null));
    g.appendChild(add);
    root.appendChild(g);
    refreshMeter();
  });
}

// All profiles live on ONE sub-page (#profpage), opened from a single row on the
// Dictation page. Editing a profile expands its own row in place (no further page).
// Visible: «what do you dictate about» (the prompt, first and main) and one optional
// field with exact spellings. Everything else sits in one collapsed «Ще»; the fields
// are always read back on Save, so already-filled enhance.* data is never wiped.
function openProfilePage(){
  const pg = $("profpage"); if (!pg) return;
  pg.hidden = false;
  const b = pg.querySelector(".pc-body"); if (b) b.scrollTop = 0;
}
function closeProfileCanvas(){
  const open = document.querySelector("#groups .pform.inl");
  if (open) { closeProfileForm(); return; }
  const pg = $("profpage"); if (pg) pg.hidden = true;
}
function closeProfileForm(){
  document.querySelectorAll("#groups .pform.inl").forEach(n => n.remove());
  document.querySelectorAll("#groups .prow.editing").forEach(n => n.classList.remove("editing"));
}
function openForm(sec, anchorRow, lang, langOptions, profile){
  const H = (k) => (typeof HX === "function" ? HX(k) : k);
  const wasOpen = anchorRow && anchorRow.classList.contains("editing");
  closeProfileForm();
  if (wasOpen) return;  // second tap on «Редагувати» folds the row back
  const f = el("div", "pform pcard inl");
  const fld = (box, label) => { const l = el("label", null, label); box.appendChild(l); return l; };
  const hint = (box, txt) => { box.appendChild(el("div", "phint", txt)); };
  const enh0 = profile && profile.enhance ? profile.enhance : null;
  const lines = (v) => (v || []).join("\n");

  // 1 — головне: про що диктуєте (це і є prompt профілю)
  const pr = el("div", "ppart"); fld(pr, T("pc.about", "Про що ви диктуєте"));
  const ta = document.createElement("textarea"); ta.rows = 3;
  ta.placeholder = T("pc.about.ph", "Напр.: Пишу листи клієнтам про ремонт квартир. Згадую Леруа Мерлен, гіпсокартон, ґрунтовку.");
  ta.value = profile ? (profile.prompt || "") : ""; pr.appendChild(ta);
  hint(pr, T("pc.about.h", "Одне-два речення своїми словами. Так Писар краще впізнає ваші слова."));
  f.appendChild(pr);

  // 2 — одне необов'язкове поле
  const gl = el("div", "ppart"); fld(gl, T("pc.gloss2", "Слова, які писати саме так (необов'язково)"));
  const gloss = document.createElement("textarea"); gloss.rows = 2;
  gloss.placeholder = T("pc.gloss2.ph", "Напр.:\nЛеруа Мерлен\nPostgreSQL");
  gloss.value = lines(enh0 && enh0.glossary); gl.appendChild(gloss);
  hint(gl, T("pc.gloss2.h", "Імена, назви, терміни. Кожне з нового рядка."));
  f.appendChild(gl);

  // 3 — «Ще» (згорнуто): назва, мова, наскільки правити, тон, «чого не писати», приклади
  const adv = document.createElement("details"); adv.className = "pc-adv";
  const sm = document.createElement("summary"); sm.innerHTML = ico("chev") + "<span></span>"; sm.lastChild.textContent = T("pc.more2", "Ще"); adv.appendChild(sm);
  const box = el("div", "penh"); adv.appendChild(box);

  const g2 = el("div", "pgrid");
  const c1 = el("div"); fld(c1, T("form.name", "Name"));
  const name = el("input"); name.type = "text"; name.value = profile ? profile.name : "";
  name.placeholder = T("pc.name.ph", "Напр.: Робота. Можна лишити порожнім"); c1.appendChild(name);
  const c2 = el("div"); fld(c2, T("form.lang", "Language"));
  const langSel = document.createElement("select");
  langOptions.forEach(code => {
    const o = document.createElement("option");
    o.value = code; o.textContent = langLabel(code);
    if (code === (profile ? (profile.language || lang) : lang)) o.selected = true;
    langSel.appendChild(o);
  });
  c2.appendChild(langSel); g2.appendChild(c1); g2.appendChild(c2); box.appendChild(g2);

  const lc = el("div"); fld(lc, H("pc.level"));
  const lvl = document.createElement("select");
  [["", H("pc.level.global")], ["punct", H("pc.level.punct")], ["clean", H("pc.level.clean")], ["rewrite", H("pc.level.rewrite")]].forEach(([v, t]) => {
    const o = document.createElement("option"); o.value = v; o.textContent = t;
    if (v === (enh0 ? enh0.level : "")) o.selected = true; lvl.appendChild(o);
  });
  lc.appendChild(lvl); hint(lc, H("pc.level.h")); box.appendChild(lc);

  const tc = el("div"); fld(tc, H("pc.tone"));
  const tone = document.createElement("select");
  [["", H("pc.tone.none")], ["casual", H("pc.tone.casual")], ["business", H("pc.tone.business")], ["neutral", H("pc.tone.neutral")]].forEach(([v, t]) => {
    const o = document.createElement("option"); o.value = v; o.textContent = t;
    if (v === (enh0 ? enh0.tone || "" : "")) o.selected = true; tone.appendChild(o);
  });
  tc.appendChild(tone); box.appendChild(tc);

  const bn = el("div"); fld(bn, H("pc.banned"));
  const banned = document.createElement("textarea"); banned.rows = 2; banned.value = lines(enh0 && enh0.banned);
  banned.placeholder = T("pc.banned.ph", "Напр.:\nтипу\nкороче"); bn.appendChild(banned); box.appendChild(bn);

  const exW = el("div"); fld(exW, H("pc.examples"));
  const exRows = [];
  const ex0 = (enh0 && enh0.examples) || [];
  for (let i = 0; i < 3; i++) {
    const r = el("div", "pgrid");
    const a = document.createElement("textarea"); a.rows = 2; a.placeholder = T("pc.ex.in.ph", "Було: леруа мерлен"); a.value = (ex0[i] || {}).in || "";
    const b = document.createElement("textarea"); b.rows = 2; b.placeholder = T("pc.ex.out.ph", "Стало: Леруа Мерлен"); b.value = (ex0[i] || {}).out || "";
    r.appendChild(a); r.appendChild(b); exW.appendChild(r); exRows.push([a, b]);
  }
  box.appendChild(exW);
  f.appendChild(adv);
  if (enh0 && (enh0.level || enh0.tone || (enh0.banned || []).length || ex0.length)) adv.open = true;

  const frow = el("div", "frow");
  const cancel = el("button", "ghost", T("form.cancel", "Cancel"));
  cancel.addEventListener("click", closeProfileForm);
  const save = el("button", "primary", T("form.save", "Save"));
  save.addEventListener("click", () => {
    const split = (t) => t.split("\n").map(x => x.trim()).filter(Boolean);
    const gl_ = split(gloss.value), bn_ = split(banned.value);
    const exs = exRows.map(([a, b]) => ({in: a.value.trim(), out: b.value.trim()})).filter(e => e.in && e.out);
    const anyAdv = !!(tone.value || gl_.length || bn_.length || exs.length);
    // the prompt is the main field; if empty the store still needs one → glossary / name
    const text = ta.value.trim();
    const prompt = text || gl_.join(", ") || name.value.trim();
    // a name is only an identifier: if left empty, take it from what the person wrote
    const autoName = (text || gl_[0] || "").split(/\s+/).slice(0, 3).join(" ").replace(/[.,;:!?]+$/, "").slice(0, 28);
    const nm = name.value.trim() || autoName;
    if (!nm) { ta.focus(); return; }
    const payload = {
      name: nm, language: langSel.value,
      prompt: prompt, original: profile ? profile.name : "",
      originalLanguage: profile ? (profile.language || lang) : "",
      enhance: (lvl.value || anyAdv) ? {
        level: lvl.value || (enh0 && enh0.level) || "clean", tone: tone.value, glossary: gl_, banned: bn_, examples: exs,
      } : "off",
    };
    closeProfileForm();
    send("save_profile", payload);  // Python persists then pushes fresh state
  });
  frow.appendChild(cancel); frow.appendChild(save); f.appendChild(frow);

  if (anchorRow) { anchorRow.classList.add("editing"); anchorRow.after(f); }
  else sec.appendChild(f);
  if (anchorRow) anchorRow.scrollIntoView({block: "start"}); else f.scrollIntoView({block: "nearest"});
  ta.focus();
}
function labelProfilePage(){
  const ic = $("prof-open-ico"); if (ic) ic.innerHTML = ico("chev");
  const bk = $("prof-back"); if (bk) { bk.innerHTML = ico("back") + "<span></span>"; bk.lastChild.textContent = T("prof.back", "Налаштування"); }
  const h1 = $("prof-h1"); if (h1) h1.textContent = T("prof.pageTitle", "Профілі");
}
(function(){
  const row = $("prof-open"), bk = $("prof-back");
  if (bk) bk.addEventListener("click", () => { closeProfileForm(); $("profpage").hidden = true; });
  if (row) {
    row.addEventListener("click", openProfilePage);
    row.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openProfilePage(); } });
  }
})();
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeProfileCanvas(); });

// A set is a named bundle of profiles activated all-at-once by ⌃⌥<digit> (the
// digit = its 1-based position). The badge label comes from Python (set.label).
function renderSets(){
  const root = $("sets"); if (!root) return;
  root.innerHTML = "";
  const sets = STATE.profile_sets || [];
  const max = STATE.max_sets || 9;
  const sec = el("section"); sec.style.marginBottom = "4px";

  if (sets.length === 0){
    const none = el("div", "srow");
    none.appendChild(el("span", "smeta", T("sets.none", "No sets yet.")));
    sec.appendChild(none);
  }

  sets.forEach((s, i) => {
    const row = el("div", "srow" + (s.active ? " on" : ""));
    row.appendChild(el("kbd", s.active ? "on" : "", s.label || ""));
    const body = el("div", "sbody");
    body.appendChild(el("div", "sname", s.name));
    const memberLabels = (s.members || []).map(m => (typeof m === "string") ? m : m.name);
    body.appendChild(el("div", "smeta", memberLabels.join(", ") || T("set.empty", "(empty set)")));
    row.appendChild(body);

    // Explicit live state: an "Active" pill when this set IS the current
    // selection (Python computes it), else an Activate button that switches to it.
    if (s.active) {
      row.appendChild(el("span", "spill", T("set.active", "Active")));
    } else {
      const act = el("button", "iconbtn ghost", T("set.activate", "Activate"));
      act.addEventListener("click", () => send("activate_set", i));  // state push marks it active
      row.appendChild(act);
    }
    const edit = el("button", "iconbtn ghost", T("prow.edit", "Edit"));
    edit.addEventListener("click", () => openSetForm(sec, row, s, i));
    const del = el("button", "iconbtn danger", T("prow.delete", "Delete"));
    let armed = false, armTimer = null;
    del.addEventListener("click", () => {
      if (!armed) {
        armed = true; del.textContent = T("prow.confirm", "Confirm?");
        armTimer = setTimeout(() => { armed = false; del.textContent = T("prow.delete", "Delete"); }, 2500);
        return;
      }
      clearTimeout(armTimer);
      send("delete_set", i);  // Python persists + re-binds, then pushes fresh state
    });
    row.appendChild(edit); row.appendChild(del);
    sec.appendChild(row);
  });

  root.appendChild(sec);
  if (sets.length < max) {
    const add = textIconBtn("addbtn ghost", "plus", T("set.add", "+ Add set").replace(/^\+\s*/, ""));
    add.addEventListener("click", () => openSetForm(sec, null, null, null));
    root.appendChild(add);
  }
}

// Inline add/edit form for a set: name + a checkbox list of every profile.
function openSetForm(sec, anchorRow, set, index){
  if (sec.parentElement.querySelector(".pform")) return;  // one open form at a time
  const f = el("div", "pform");

  f.appendChild(el("label", null, T("form.name", "Name")));
  const name = el("input"); name.type = "text"; name.value = set ? set.name : "";
  name.placeholder = T("set.namePh", "e.g. Coding"); f.appendChild(name);

  f.appendChild(el("label", null, T("set.members", "Profiles in set")));
  const list = el("div", "setmembers");
  const profiles = STATE.profiles || [];
  // Identity is (name, language) — the same name can exist once per language,
  // so membership is a Set of "name language" keys, not bare names; each
  // checkbox carries its own profile index rather than a (possibly ambiguous)
  // name string. Legacy sets saved bare name strings — treat those as
  // "any language" for backward compat.
  const memberKey = (m) => (typeof m === "string") ? m : (m.name + " " + m.language);
  const legacyNames = new Set((set ? (set.members || []) : []).filter(m => typeof m === "string"));
  const chosen = new Set((set ? (set.members || []) : []).map(memberKey));
  const boxes = [];
  if (profiles.length === 0) list.appendChild(el("div", "none", "—"));
  profiles.forEach((p, i) => {
    const lab = el("label");
    const lang = p.language || "uk";
    const cb = el("input"); cb.type = "checkbox";
    cb.checked = chosen.has(p.name + " " + lang) || legacyNames.has(p.name);
    cb.dataset.idx = String(i);
    cb.addEventListener("change", updateMeters);
    lab.appendChild(cb);
    lab.appendChild(el("span", null, p.name));
    lab.appendChild(el("span", "mlang", langLabel(lang)));
    list.appendChild(lab); boxes.push(cb);
  });
  f.appendChild(list);

  // Token budget per language — whisper composes one prompt per decode language,
  // so the budget is per-language. Shows the user when a selection overflows
  // (the meter turns red), which they couldn't otherwise see while ticking boxes.
  const BUDGET = STATE.token_budget || 224;
  const meterbox = el("div"); meterbox.style.margin = "0 0 11px";
  f.appendChild(meterbox);
  function updateMeters(){
    meterbox.innerHTML = "";
    const byLang = {};
    boxes.forEach(b => {
      if (!b.checked) return;
      const p = profiles[Number(b.dataset.idx)]; if (!p) return;
      const l = p.language || "uk";
      byLang[l] = (byLang[l] || 0) + est(p.prompt || "");
    });
    Object.keys(byLang).sort().forEach(l => {
      const used = byLang[l], over = used > BUDGET;
      const head = el("div", "plang");
      head.appendChild(el("span", "name", langLabel(l)));
      const meter = el("div", "meter" + (over ? " over" : "")); const bar = el("i");
      bar.style.width = Math.min(100, used / BUDGET * 100) + "%"; meter.appendChild(bar);
      head.appendChild(meter);
      head.appendChild(el("span", "count", used + "/" + BUDGET));
      meterbox.appendChild(head);
    });
  }
  updateMeters();

  const frow = el("div", "frow");
  const cancel = el("button", "ghost", T("form.cancel", "Cancel"));
  cancel.addEventListener("click", () => f.remove());
  const save = el("button", "primary", T("form.save", "Save"));
  save.addEventListener("click", () => {
    const nm = name.value.trim(); if (!nm) { name.focus(); return; }
    const members = boxes.filter(b => b.checked).map(b => {
      const p = profiles[Number(b.dataset.idx)];
      return {name: p.name, language: p.language || "uk"};
    });
    send("save_set", {index: (index === null || index === undefined) ? null : index, name: nm, members});
  });
  frow.appendChild(cancel); frow.appendChild(save);
  f.appendChild(frow);

  if (anchorRow) anchorRow.after(f); else sec.appendChild(f);
  name.focus();
}

// Set shortcuts on the Hotkeys screen — discoverable alongside the others and
// reassignable here. The set's membership is edited on the Profiles screen.
function renderSetShortcuts(){
  const root = $("set-shortcuts"); if (!root) return;
  root.innerHTML = "";
  const sets = STATE.profile_sets || [];
  if (sets.length === 0){
    root.appendChild(el("div", "ai", T("sets.none", "No sets yet.")));
    return;
  }
  const wrap = el("div", "kslist");
  sets.forEach((s, i) => {
    const row = el("div", "ksrow");
    row.appendChild(el("kbd", s.active ? "on" : "", s.label || ""));
    row.appendChild(el("span", "kslabel", s.name));
    // Reassignable: a set always has a working shortcut (default ⌃⌥<digit>),
    // and can be rebound to any key. "assigned" means a custom override is set.
    const btn = el("button", "iconbtn ghost", T("langhk.change", "Change…"));
    btn.addEventListener("click", () => {
      btn.textContent = T("hotkey.press", "Press keys…");
      send("capture_hotkey", "set:" + i);
    });
    row.appendChild(btn);
    if (s.assigned) {
      const clr = iconBtn("ghost clearbtn", "x", T("langhk.clear", "Прибрати"));
      clr.title = T("sethk.reset", "Reset to default");
      clr.addEventListener("click", () => send("clear_hotkey", "set:" + i));
      row.appendChild(clr);
    }
    wrap.appendChild(row);
  });
  root.appendChild(wrap);
}

// ── Hotkeys (re-rendered on every state push) ──────────────────────────────
const flagCode = (a) => FLAGS[a] ? a : "auto";
function flagImg(code, size){
  const i = el("img", "flag"); i.width = size; i.height = size; i.alt = "";
  i.src = FLAGS[code] || FLAGS.auto || "";
  return i;
}
const plainLabel = (s) => String(s || "").replace(/^\S+\s+/, (m) => /[\p{L}\p{N}]/u.test(m) ? m : "");
function hkRow(h){
  const row = el("div", "ksrow");
  const lab = el("span", "kslabel");
  lab.appendChild(flagImg(flagCode(h.action), 20));
  lab.appendChild(el("span", null, plainLabel(h.lang_label)));
  row.appendChild(lab);
  row.appendChild(el("kbd", h.assigned ? "" : "muted", h.assigned ? h.label : "—"));
  const btn = el("button", "iconbtn ghost",
    h.assigned ? T("langhk.change", "Change…") : T("langhk.assign", "Assign…"));
  btn.addEventListener("click", () => {
    btn.textContent = T("hotkey.press", "Press keys…");
    send("capture_hotkey", h.action);
  });
  row.appendChild(btn);
  if (h.assigned) {
    const clr = iconBtn("ghost clearbtn", "x", T("langhk.clear", "Прибрати"));
    clr.title = T("langhk.remove", "Remove shortcut");
    clr.addEventListener("click", () => send("clear_hotkey", h.action));
    row.appendChild(clr);
  }
  return row;
}
function renderHotkeys(){
  const lbl = STATE.hotkey_label || "Caps Lock";
  const tog = $("hk-toggle"); if (tog) tog.textContent = lbl;
  const obk = $("ob-hk"); if (obk) obk.textContent = lbl;
  const lead = $("ob-hk-lead");
  if (lead) lead.textContent = T("v4.ob2.lead", "Натисни {k}, скажи фразу, натисни ще раз.").replace("{k}", lbl);
  const wrap = $("lang-hotkeys");
  if (!wrap) return;
  const wasOpen = wrap.querySelector("details") && wrap.querySelector("details").open;
  wrap.innerHTML = "";
  const all = STATE.lang_hotkeys || [];
  const fav = all.filter(h => h.assigned), rest = all.filter(h => !h.assigned);
  fav.forEach(h => wrap.appendChild(hkRow(h)));
  if (rest.length) {
    const d = el("details", "more");
    d.open = !!wasOpen || fav.length === 0;
    const sm = el("summary");
    sm.appendChild(el("span", null, T("v4.moreLangs", "Ще {n} мов").replace("{n}", rest.length)));
    sm.insertAdjacentHTML("beforeend", '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="m6 3.5 4.5 4.5L6 12.5"/></svg>');
    d.appendChild(sm);
    rest.forEach(h => d.appendChild(hkRow(h)));
    wrap.appendChild(d);
  }
}

// ── File transcription (re-rendered on every state push) ───────────────────
function renderFt(){
  const warn = $("ft-warn");
  if (!warn) return;
  const q = STATE.ft_queue || {state: "idle", items: [], done_count: 0, total: 0};
  const active = q.state === "scanning" || q.state === "running" || q.state === "pausing" || q.state === "paused";

  if (STATE.ft_ffmpeg_ok === false) {
    warn.style.display = "block";
    warn.textContent = T("ft.noFfmpeg",
      "ffmpeg not found — install it: brew install ffmpeg");
  } else {
    warn.style.display = "none";
  }
  // Picking stays available while the queue runs — it appends instead of
  // replacing, which is the only way to add a file mid-run. Language and hint
  // are frozen for the run, so an appended file is read the same way.
  const pick = $("ft-pick");
  pick.disabled = STATE.ft_ffmpeg_ok === false;
  pick.textContent = active ? T("ft.pick.add", "Add to queue…")
                            : T("ft.pick.btn", "Choose files…");

  // Output folder (shared with the meeting screen — same setting, two places).
  for (const p of ["mt", "ft"]) {
    const lbl = $(p + "-path");
    if (lbl) lbl.textContent = STATE.transcripts_dir || "";
    const reset = $(p + "-reset");
    if (reset) reset.style.display = STATE.transcripts_dir_custom ? "" : "none";
  }
  $("ft-lang").disabled = active;
  // підказки на час роботи черги заморожені (одне налаштування для файлів і зустрічей)
  $("hint-src").disabled = active; $("hint-text").disabled = active;
  if ($("hint-src")._ui) $("hint-src")._ui.querySelectorAll("button").forEach(b => { b.disabled = active; });

  $("ft-queue-sec").style.display = q.state === "idle" ? "none" : "block";
  if (q.state === "idle") return;

  const current = q.items.find(i => i.status === "running");
  const pct = Math.round(((current || {}).progress || 0) * 100);
  $("ft-bar").style.width = (q.state === "done" ? 100 : pct) + "%";

  const st = $("ft-qstatus");
  const counts = q.done_count + "/" + q.total;
  st.style.color = "";
  if (q.state === "scanning") {
    st.textContent = T("ft.scanning", "Checking files…");
  } else if (q.state === "running") {
    // Друга фаза має власне імʼя: шкала в хвості майже не рухається, і без
    // цього рядка «Транскрибую… 100%» читалось як «готово», поки мак ще гріється.
    // Пауза через тепло — не зупинка і не помилка, і людина мусить бачити
    // САМЕ це, разом із градусами: інакше завмерла шкала читається як зависання.
    const ph = (current && current.phase) || "";
    const label = ph.startsWith("cool")
      ? T("ft.cooling", "Letting the Mac cool down…").replace("{t}", ph.split(":")[1] || "")
      : ph === "diarize"
      ? T("ft.diarizing", "Splitting speakers…") : T("ft.running", "Transcribing…");
    st.textContent = label + " " + counts + " · " + pct + "%";
  } else if (q.state === "pausing") {
    st.textContent = T("ft.pausing", "Finishing the current fragment…") + " — " + counts;
  } else if (q.state === "paused") {
    st.textContent = T("ft.paused", "Paused") + " — " + counts;
  } else if (q.state === "cancelled") {
    st.textContent = T("ft.cancelled", "Cancelled") + " — " + counts;
  } else {
    st.textContent = T("ft.qdone", "Done") + " — " + counts;
  }

  $("ft-pause").style.display = (q.state === "running" || q.state === "pausing" || q.state === "paused") ? "" : "none";
  $("ft-pause").textContent = (q.state === "pausing" || q.state === "paused")
    ? T("ft.resume", "Resume") : T("ft.pause", "Pause");
  $("ft-cancel-all").style.display = active ? "" : "none";

  // File names come from the filesystem — build rows via textContent, never HTML.
  const list = $("ft-qlist");
  list.textContent = "";
  q.items.forEach(item => {
    const row = document.createElement("div");
    row.className = "qrow";
    const name = document.createElement("span");
    name.className = "qn";
    name.textContent = item.name;
    if (item.status === "skipped" || item.status === "cancelled") name.style.opacity = "0.5";
    row.appendChild(name);

    const stat = document.createElement("span");
    stat.className = "qs";
    if (item.status === "pending") {
      stat.textContent = T("ft.item.pending", "queued");
    } else if (item.status === "running") {
      stat.textContent = item.phase === "diarize"
        ? T("ft.item.diar", "splitting speakers…")
        : Math.round((item.progress || 0) * 100) + "%";
    } else if (item.status === "done") {
      const link = document.createElement("a");
      link.textContent = T("ft.reveal", "Show in Finder");
      link.href = "#";
      link.dataset.ftAct = "ft_open_result";
      link.dataset.ftId = item.id;
      stat.textContent = T("ft.item.done", "done") + " · ";
      stat.appendChild(link);
    } else if (item.status === "error") {
      stat.textContent = item.error;
      stat.style.color = "var(--red)";
    } else if (item.status === "skipped") {
      stat.textContent = T("ft.item.skipped", "skipped") + ": " + item.error;
      stat.style.color = "var(--red)";
    } else {
      stat.textContent = T("ft.item.cancelled", "cancelled");
    }
    row.appendChild(stat);

    if (item.status === "pending" || item.status === "running") {
      const x = iconBtn("ghost clearbtn", "x", T("ft.item.remove", "Remove from queue"));
      x.dataset.ftAct = "ft_remove";
      x.dataset.ftId = item.id;
      row.appendChild(x);
    }
    list.appendChild(row);
  });
}

// ═══ v4 window: navigation, history, permissions, onboarding, seg/step skins ═══
const FLAGS = /*__FLAGS__*/{};
const VIEW_ALIAS = {main: "sys", profiles: "dict", hotkeys: "dict", enhance: "dict",
  meeting: "meet", ft: "meet"};
function show(name){
  const wantProfiles = name === "profiles";
  name = VIEW_ALIAS[name] || name;
  view = name;
  document.querySelectorAll(".view").forEach(v => v.classList.toggle("on", v.id === "v-" + name));
  document.querySelectorAll(".nav").forEach(b => b.classList.toggle("on", b.dataset.v === name));
  document.querySelectorAll(".scroll").forEach(s => { s.scrollTop = 0; });
  if (wantProfiles && typeof openProfilePage === "function") openProfilePage();
  else { const pp = document.getElementById("profpage"); if (pp && !pp.hidden) { pp.hidden = true; } }
}
document.querySelectorAll(".nav").forEach(b => b.addEventListener("click", () => show(b.dataset.v)));
function setCompact(on, save){
  $("sb").classList.toggle("compact", on);
  const lab = on ? T("v4.sb.expand", "Розгорнути панель") : T("v4.sb.collapse", "Згорнути панель");
  const tg = $("sb-tog"); tg.title = lab; tg.setAttribute("aria-label", lab);
  if (save) send("sb_compact", on);
}
function navTips(){
  document.querySelectorAll(".nav").forEach(b => { const sp = b.querySelector("span"); if (sp) b.title = sp.textContent; });
  setCompact($("sb").classList.contains("compact"), false);
}
$("sb-tog").addEventListener("click", () => setCompact(!$("sb").classList.contains("compact"), true));

// toast replaces the old inline notice line (visible from every section)
flash = function(msg){
  let t = $("toast");
  if (!t) {
    t = el("div"); t.id = "toast";
    t.style.cssText = "position:fixed;left:50%;bottom:18px;transform:translateX(-50%);z-index:50;" +
      "background:var(--tx);color:var(--win);padding:8px 14px;border-radius:9px;font-size:12px;" +
      "box-shadow:0 6px 20px rgba(0,0,0,.25);display:none;max-width:70vw";
    document.body.appendChild(t);
  }
  t.textContent = msg; t.style.display = "block";
  clearTimeout(flashTimer); flashTimer = setTimeout(() => { t.style.display = "none"; }, 3500);
};

const V4 = (function(){
  const hist = {sel: null, kind: "all", q: ""};
  let obStep = 0, obLang = null, obOpen = false, histSig = "", permSig = "";
  const hsig = () => (STATE.history || []).map(h => h.id + ":" + (h.words || 0) + (h.live ? "L" : "") + ((h.turns || []).length) + (h.turns || []).map(t => (t.who || "") + (t.unk ? "?" : "")).join("")).join(",") + "|" + hist.q + "|" + hist.kind + "|" + hist.sel + "|" + STATE.ui_lang;

  // ── seg / step skins over the real <select>s (ids and handlers unchanged) ──
  function skin(){
    document.querySelectorAll("select[data-seg]").forEach(sel => {
      let box = sel._ui;
      if (!box) {
        box = el("div", "seg"); sel._ui = box; sel.style.display = "none";
        sel.after(box);
        box.addEventListener("click", (e) => {
          const b = e.target.closest("button"); if (!b || sel.disabled) return;
          sel.value = b.dataset.v; sel.dispatchEvent(new Event("change")); skin();
        });
      }
      box.innerHTML = "";
      [...sel.options].forEach(o => {
        const b = el("button", o.value === sel.value ? "on" : "", o.textContent);
        b.type = "button"; b.dataset.v = o.value; b.disabled = sel.disabled; box.appendChild(b);
      });
    });
    document.querySelectorAll("select[data-step]").forEach(sel => {
      let box = sel._ui;
      if (!box) {
        box = el("div", "step"); sel._ui = box; sel.style.display = "none";
        const m = iconBtn("", "minus", T("step.less", "Менше")), p = iconBtn("", "plus", T("step.more", "Більше")), v = el("span");
        m.type = p.type = "button"; box.append(m, v, p); sel.after(box);
        const go = (d) => {
          const i = Math.max(0, Math.min(sel.options.length - 1, sel.selectedIndex + d));
          if (i === sel.selectedIndex) return;
          sel.selectedIndex = i; sel.dispatchEvent(new Event("change")); skin();
        };
        m.addEventListener("click", () => go(-1)); p.addEventListener("click", () => go(1));
      }
      const o = sel.options[sel.selectedIndex];
      box.querySelector("span").textContent = o ? o.textContent : "";
    });
  }

  // ── history ────────────────────────────────────────────────────────────────
  const HXD = {
    uk: {live: "Йде запис", liveNote: "Йде запис — текст дописується просто зараз", voices: "Голоси",
      unk: "Не розпізнано", assign: "Призначити голос", pick: "Чий це голос?", newv: "Новий голос", rename: "Натисни, щоб назвати голос",
      orig: "Як було сказано (до покращення)", paste: "Вставити ще раз", pasteHint: "Текст у буфері. Натисни ⌃⌘V у потрібному полі.",
      noText: "Текст цього запису не збережено — лишився тільки звук (старий запис).",
      keepHead: "Зберігається", keepDict: "тексти диктовок (журнал, без автоочистки)", keepMeet: "тексти зустрічей і файлів",
      keepAudio: "аудіо диктовок — останні {n}", keepAudioOff: "аудіо диктовок — не зберігається",
      keepMeetAudio: "аудіо зустрічей — останні {n}", keepMeetAll: "аудіо зустрічей — усе", n: "диктовок", d: "днів"},
    en: {live: "Recording", liveNote: "Recording — the text is being added right now", voices: "Voices",
      unk: "Not recognised", assign: "Assign voice", pick: "Whose voice?", newv: "New voice", rename: "Click to name this voice",
      orig: "As spoken (before enhancement)", paste: "Paste again", pasteHint: "Text is on the clipboard. Press ⌃⌘V in any field.",
      noText: "The text of this entry was not kept — only the audio is left (older recording).",
      keepHead: "Kept", keepDict: "dictation texts (journal, never auto-cleaned)", keepMeet: "meeting and file transcripts",
      keepAudio: "dictation audio — last {n}", keepAudioOff: "dictation audio — not saved",
      keepMeetAudio: "meeting audio — last {n}", keepMeetAll: "meeting audio — everything", n: "dictations", d: "days"},
  };
  Object.assign(HXD.uk, {"g.general": "Загальне", "g.startup": "Запуск", "g.model": "Розпізнавання голосів", "g.thermal": "Тепло Мака",
    "g.keep": "Що зберігати", "g.folders": "Де лежать файли", "showwin": "Показувати вікно зустрічі",
    "showwin.h": "Острів із текстом, що дописується. Вимкнено — запис іде тихо, текст видно лише в Історії."});
  Object.assign(HXD.en, {"g.general": "General", "g.startup": "Startup", "g.model": "Speaker recognition", "g.thermal": "Heat: keep the Mac cool",
    "g.keep": "What to keep", "g.folders": "Where files live", "showwin": "Show the meeting window",
    "showwin.h": "The island with the text as it is written. Off — recording runs silently, the text shows only in History."});
  Object.assign(HXD.uk, {"pc.basic": "Основне", "pc.prime": "Речення-підказка для розпізнавання", "pc.prime.h": "Необовʼязково. Одне природне речення з вашими словами — так Писар краще їх впізнає.",
    "pc.enh": "Стиль покращення тексту", "pc.enh.h": "Як переписувати диктовку, коли вмикнене покращення. Без власного стилю діє загальний.",
    "pc.enh.on": "Свій стиль для цього профілю", "pc.level": "Наскільки правити", "pc.level.punct": "Лише розділові знаки",
    "pc.level.clean": "Прибрати слова-паразити", "pc.level.rewrite": "Переписати охайніше", "pc.tone": "Тон", "pc.tone.none": "Не задавати",
    "pc.tone.casual": "Невимушений", "pc.tone.business": "Діловий", "pc.tone.neutral": "Нейтральний",
    "pc.gloss": "Слова, які писати саме так (по одному в рядок)", "pc.banned": "Чого не писати (по одному в рядок)",
    "pc.examples": "Приклади: було - стало (до трьох)", "pc.ex.in": "Було", "pc.ex.out": "Стало",
    "pc.back": "Профілі", "pc.new": "Новий профіль", "pc.more": "Додатково", "pc.level.global": "Як у загальних налаштуваннях",
    "pc.level.h": "Профіль може правити текст інакше, ніж решта. Хто нічого не вибирає, лишається на загальних налаштуваннях."});
  Object.assign(HXD.en, {"pc.basic": "Basics", "pc.prime": "Hint sentence for recognition", "pc.prime.h": "Optional. One natural sentence with your words so Pysar recognises them better.",
    "pc.enh": "Text enhancement style", "pc.enh.h": "How to rewrite the dictation when enhancement is on. Without a custom style the global one applies.",
    "pc.enh.on": "Custom style for this profile", "pc.level": "How much to change", "pc.level.punct": "Punctuation only",
    "pc.level.clean": "Remove filler words", "pc.level.rewrite": "Rewrite more neatly", "pc.tone": "Tone", "pc.tone.none": "Do not set",
    "pc.tone.casual": "Casual", "pc.tone.business": "Business", "pc.tone.neutral": "Neutral",
    "pc.gloss": "Words to spell exactly (one per line)", "pc.banned": "Never write (one per line)",
    "pc.examples": "Examples: before - after (up to three)", "pc.ex.in": "Before", "pc.ex.out": "After",
    "pc.back": "Profiles", "pc.new": "New profile", "pc.more": "More options", "pc.level.global": "Same as general settings",
    "pc.level.h": "A profile can edit text differently from the rest. Leave it on the general setting if unsure."});
  const HX = (k) => (HXD[STATE.ui_lang === "en" ? "en" : "uk"] || HXD.uk)[k] || HXD.uk[k] || k;
  window.HX = HX;
  function renderKeep(){
    const k = $("h-keep"); if (!k) return;
    const st = STATE.hist_stats || {dictations: 0, days: 0};
    const parts = [HX("keepDict") + (st.dictations ? " — " + st.dictations + " " + HX("n") + ", " + st.days + " " + HX("d") : ""), HX("keepMeet"),
      STATE.save_recordings ? HX("keepAudio").replace("{n}", STATE.keep_last) : HX("keepAudioOff"),
      STATE.meeting_keep_last > 0 ? HX("keepMeetAudio").replace("{n}", STATE.meeting_keep_last) : HX("keepMeetAll")];
    k.innerHTML = "<b>" + HX("keepHead") + ":</b> " + parts.join("; ") + ".";
  }
  setInterval(() => { if (!document.hidden && view === "hist") { try { send("hist_poll"); } catch(e) {} } }, 2000);
  const ICON = {
    dict: '<path d="M4 1.8h5l3 3V14H4z"/><path d="M6 8h4M6 10.6h4"/>',
    meet: '<circle cx="6" cy="5.6" r="2.2"/><path d="M2 13c.4-2.4 2-3.6 4-3.6s3.6 1.2 4 3.6"/><path d="M10.4 3.6a2.1 2.1 0 0 1 0 4M12 9.6c1.2.6 1.8 1.6 2 3"/>',
    file: '<path d="M4 1.8h5l3 3V14H4z"/><path d="M8.8 1.8v3.2H12"/>',
  };
  const svg = (k) => '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">' + ICON[k] + '</svg>';
  const ttl = (h) => h.title || (h.kind === "meet"
    ? T("v4.hist.meetTitle", "Зустріч") + " " + h.time : T("v4.hist.dictTitle", "Диктовка"));
  const metaOf = (h) => {
    const bits = [h.time];
    if (h.kind === "dict") { if (h.dur) bits.push(h.dur + " " + T("v4.sec", "с")); }
    else if (h.words) bits.push(h.words + " " + T("v4.words", "слів"));
    return bits.join(" · ");
  };
  function dayLabel(iso){
    const d = new Date(iso + "T12:00:00"), now = new Date();
    const dd = Math.round((new Date(now.getFullYear(), now.getMonth(), now.getDate()) -
      new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 86400000);
    if (dd === 0) return T("v4.today", "Сьогодні");
    if (dd === 1) return T("v4.yesterday", "Вчора");
    return d.toLocaleDateString(STATE.ui_lang === "en" ? "en-GB" : "uk-UA", {weekday: "short", day: "numeric", month: "long"});
  }
  function visible(){
    const q = hist.q.trim().toLowerCase();
    return (STATE.history || []).filter(h =>
      (hist.kind === "all" || (hist.kind === "dict" ? h.kind === "dict" : h.kind !== "dict")) &&
      (!q || (ttl(h) + " " + (h.text || "") + " " + (h.orig || "") + " " + (h.app || "")).toLowerCase().includes(q)));
  }
  function renderHist(){
    const list = $("h-list"), det = $("h-detail");
    if (!list) return;
    histSig = ""; renderKeep();
    const items = visible();
    if (!items.find(h => h.id === hist.sel)) hist.sel = items.length ? items[0].id : null;
    list.innerHTML = "";
    if (!items.length) {
      list.appendChild(el("div", "empty", (STATE.history || []).length
        ? T("v4.hist.none", "Нічого не знайшли.")
        : T("v4.hist.empty", "Тут з’являться твої диктовки й зустрічі.")));
    }
    let day = null;
    items.forEach(h => {
      if (h.day !== day) { day = h.day; list.appendChild(el("div", "dayh", dayLabel(h.day))); }
      const b = el("button", "item" + (h.id === hist.sel ? " on" : "") + (h.live ? " live" : ""));
      b.type = "button";
      b.insertAdjacentHTML("beforeend", '<span class="ti">' + svg(h.kind) + '</span>');
      const tx = el("span", "tx"); tx.appendChild(el("b", null, ttl(h)));
      if (h.live) tx.insertAdjacentHTML("beforeend", '<span class="livebadge"><i></i>' + HX("live") + '</span>');
      tx.appendChild(el("em", null, metaOf(h)));
      b.appendChild(tx);
      b.addEventListener("click", () => { hist.sel = h.id; renderHist(); });
      list.appendChild(b);
    });
    det.innerHTML = "";
    histSig = hsig();
    const h = items.find(x => x.id === hist.sel);
    if (!h) return;
    const d = el("div", "det");
    d.appendChild(el("div", "cap", dayLabel(h.day) + ", " + metaOf(h)));
    if (h.kind !== "dict") d.appendChild(el("h2", "dt", ttl(h)));
    if (h.live) d.insertAdjacentHTML("beforeend", '<div class="livebadge"><i></i>' + HX("liveNote") + '</div>');
    if (h.kind === "dict" && (h.app || h.lang || (h.profiles || []).length)) {
      const m = el("div", "meta");
      if (h.app && h.app !== "?") m.appendChild(el("span", null, h.app));
      if (h.lang) m.appendChild(el("span", null, h.lang.toUpperCase()));
      (h.profiles || []).forEach(pn => m.appendChild(el("span", null, pn)));
      d.appendChild(m);
    }
    if (h.turns && h.turns.length && (h.live || h.turns.some(t => t.who))) {
      if ((h.voices || []).length) {
        const vs = el("div", "meta");
        vs.appendChild(el("span", null, HX("voices") + ": " + h.voices.length));
        h.voices.forEach(v => vs.appendChild(el("span", null, v)));
        d.appendChild(vs);
      }
      const tl = el("div", "turns"), idx = {};
      const known = [];
      h.turns.forEach(t => { if (!t.unk && t.raw && !known.some(k => k.raw === t.raw)) known.push({raw: t.raw, who: t.who}); });
      const nextNew = () => { let n = 1; while (known.some(k => k.raw === "Голос " + n)) n++; return "Голос " + n; };
      h.turns.forEach(t => {
        const key = t.unk ? "" : t.raw;
        if (key && !(key in idx)) idx[key] = Object.keys(idx).length % 4;
        const r = el("div", "turn v" + (t.unk ? 0 : (idx[key] || 0)) + (t.unk ? " unk" : ""));
        const w = el("div", "w");
        if (t.unk) {
          const mk = el("span", "vunk", HX("unk"));
          const asg = el("button", "vasg", HX("assign")); asg.type = "button";
          asg.addEventListener("click", () => {
            const sel = el("select", "vsel");
            sel.appendChild(new Option(HX("pick"), ""));
            known.forEach(k => sel.appendChild(new Option(k.who, k.raw)));
            sel.appendChild(new Option(HX("newv"), nextNew()));
            sel.addEventListener("change", () => { if (sel.value) send("voice_assign", {id: h.id, i: t.i, raw: sel.value}); });
            asg.replaceWith(sel); sel.focus();
          });
          w.append(mk, asg);
        } else {
          const nm = el("button", "vname", t.who || "—"); nm.type = "button"; nm.title = HX("rename");
          nm.addEventListener("click", () => {
            const inp = el("input", "vinp"); inp.value = t.who; inp.maxLength = 60;
            let done = false;
            const fin = (save) => {
              if (done) return; done = true;
              if (save && inp.value.trim() !== t.who) send("voice_rename", {id: h.id, raw: t.raw, name: inp.value.trim()});
              else renderHist();
            };
            inp.addEventListener("keydown", (e) => { if (e.key === "Enter") fin(true); if (e.key === "Escape") fin(false); });
            inp.addEventListener("blur", () => fin(true));
            nm.replaceWith(inp); inp.focus(); inp.select();
          });
          w.appendChild(nm);
        }
        if (t.t) w.appendChild(el("em", null, t.t));
        r.appendChild(w); r.appendChild(el("div", "x", t.text)); tl.appendChild(r);
      });
      d.appendChild(tl);
    } else {
      d.appendChild(el("p", "body", h.text || T("v4.hist.noText", HX("noText"))));
    }
    if (h.orig) { d.appendChild(el("div", "lbl", HX("orig"))); d.appendChild(el("div", "orig", h.orig)); }
    const acts = el("div", "acts");
    const add = (txt, cls, act) => {
      const b = el("button", cls, txt); b.type = "button";
      b.addEventListener("click", () => send(act, h.id)); acts.appendChild(b);
    };
    if (h.can_text) { add(T("v4.hist.open", "Відкрити текст"), "primary", "hist_open"); add(T("v4.hist.copy", "Скопіювати"), "", "hist_copy"); }
    if (h.can_paste) { add(HX("paste"), "primary", "hist_paste"); add(T("v4.hist.copy", "Скопіювати"), "", "hist_copy_text"); }
    if (!h.can_paste) add(T("v4.hist.reveal", "Показати у Finder"), "", "hist_reveal");
    d.appendChild(acts); det.appendChild(d);
  }
  function selectHist(id){
    if (!id) return;
    hist.kind = "all"; hist.q = ""; hist.sel = id;
    const q = $("h-q"); if (q) q.value = "";
    $("h-kind").querySelectorAll("button").forEach(x => x.classList.toggle("on", x.dataset.k === "all"));
    renderHist();
  }
  function renderHistIfChanged(){ const g = hsig(); if (g !== histSig) { renderHist(); } }
  $("h-q").addEventListener("input", (e) => { hist.q = e.target.value; renderHist(); });
  $("h-kind").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    hist.kind = b.dataset.k;
    $("h-kind").querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b));
    renderHist();
  });

  // ── permissions (system section + onboarding step 1) ───────────────────────
  const PERMS = [
    ["mic", "v4.perm.mic", "Мікрофон", "v4.perm.mic.s", "Щоб чути вас"],
    ["kbd", "v4.perm.kbd", "Керування клавіатурою", "v4.perm.kbd.s", "Щоб ловити гарячу клавішу й вставляти текст"],
    ["screen", "v4.perm.screen", "Запис екрана й звуку", "v4.perm.screen.s", "Щоб записувати звук зустрічей"],
  ];
  function permRows(root, onboarding){
    root.innerHTML = "";
    const P = STATE.perms || {};
    PERMS.forEach(([k, lk, ld, sk, sd]) => {
      const row = el("div", "row"), lab = el("div", "lab");
      lab.appendChild(el("span", null, T(lk, ld))); lab.appendChild(el("span", "sub", T(sk, sd)));
      const ctl = el("div", "ctl");
      if (P[k] === true) {
        ctl.insertAdjacentHTML("beforeend", '<span class="st ok"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m3.5 8.4 3 3 6-6.6"/></svg>' + T("v4.perm.ok", "Дозволено") + '</span>');
      } else {
        if (!onboarding) ctl.appendChild(el("span", "st no", T("v4.perm.need", "Потрібно")));
        const b = el("button", null, onboarding ? T("v4.perm.allow", "Дозволити") : T("v4.perm.open", "Відкрити налаштування"));
        b.type = "button"; b.className = "ghost"; b.addEventListener("click", () => send("perm_request", k)); ctl.appendChild(b);
      }
      row.append(lab, ctl); root.appendChild(row);
    });
  }

  // ── onboarding ─────────────────────────────────────────────────────────────
  const OB_LANGS = ["uk", "en", "ru", "de", "pl", "es", "fr", "auto"];
  function obShow(step){
    obStep = step;
    try { send("ob_step", obOpen ? step : 0); } catch(e) {}
    ["ob1", "ob2", "ob3"].forEach((id, i) => $(id).classList.toggle("on", obOpen && i + 1 === step));
  }
  window.pysarOnbTry = function(t){
    const f = $("ob-try"); if (!f) return;
    f.value = (f.value ? f.value + " " : "") + t; f.focus();
  };
  function obClose(){
    obOpen = false; obShow(0);
  }
  function renderOb(){
    const g = $("ob-langs"); g.innerHTML = "";
    const names = {};
    (STATE.lang_hotkeys || []).forEach(h => { names[h.action] = plainLabel(h.lang_label); });
    const cur = obLang || STATE.current_lang || "uk";
    OB_LANGS.forEach(code => {
      const b = el("button", "lt" + (code === cur ? " on" : "")); b.type = "button";
      b.appendChild(flagImg(flagCode(code), 24));
      b.appendChild(el("span", null, names[code] || (STATE.t && STATE.t["lang." + code]) || code.toUpperCase()));
      b.addEventListener("click", () => { obLang = code; renderOb(); });
      g.appendChild(b);
    });
    permRows($("ob-perms"), true);
  }
  document.querySelectorAll(".ob [data-go]").forEach(b =>
    b.addEventListener("click", () => obShow(Number(b.dataset.go))));
  $("ob-skip").addEventListener("click", () => { send("ob_finish", {skip: true}); obClose(); });
  $("ob-done").addEventListener("click", () => { send("ob_finish", {lang: obLang || null}); obClose(); });
  $("ob-change-hk").addEventListener("click", () => {
    $("ob-hk").textContent = T("hotkey.press", "Press keys…");
    send("capture_hotkey", "__toggle__");
  });

  // ── clear-older (two-step, never auto) ────────────────────────────────────
  $("clear-ask").addEventListener("click", () => {
    const d = $("clear-days").value;
    $("clear-msg").textContent = T("v4.clear.msg", "Старші за {n} дн.?").replace("{n}", d);
    $("clear-confirm").classList.add("on"); $("clear-ask").style.display = "none"; $("clear-days").style.display = "none";
  });
  const clearDone = () => {
    $("clear-confirm").classList.remove("on"); $("clear-ask").style.display = ""; $("clear-days").style.display = "";
  };
  $("clear-no").addEventListener("click", clearDone);
  $("clear-yes").addEventListener("click", () => { send("clear_older", parseInt($("clear-days").value, 10)); clearDone(); });
  $("show-log").addEventListener("click", () => send("show_log"));
  $("redo-ob").addEventListener("click", () => { obOpen = true; renderOb(); obShow(1); });

  function icons(){
    const u = STATE.app_icon || "";
    ["appicon", "appicon2"].forEach(i => { const n = $(i); if (n && u) n.src = u; });
  }
  function placeholders(){
    document.querySelectorAll("[data-i18n-ph]").forEach(n => {
      const v = STATE.t && STATE.t[n.getAttribute("data-i18n-ph")]; if (v) n.placeholder = v;
    });
  }
  function afterApply(){
    document.querySelectorAll("[data-hx]").forEach(n => { n.textContent = HX(n.dataset.hx); });
    const sw = $("mt-showwin"); if (sw) sw.checked = STATE.meeting_hidden !== true;
    skin(); renderHistIfChanged(); icons(); placeholders(); navTips();
    const ps = JSON.stringify(STATE.perms || {}) + STATE.ui_lang;
    if (ps !== permSig) { permSig = ps; permRows($("perms"), false); }
    if (obOpen) renderOb();
    if (!obOpen && STATE.onboarding_show && !V4._seen) { V4._seen = true; obOpen = true; renderOb(); obShow(1); }
  }
  function init(){
    const rd = window.renderDiar;
    if (rd) window.renderDiar = function(){ rd(); skin(); };
    afterApply();
    if (STATE.sb_compact) $("sb").classList.add("compact");
    navTips();
    show(STATE.open_screen || "hist");
    if (STATE.open_hist) selectHist(STATE.open_hist);
  }
  return {init, afterApply, sync: skin, selectHist, _seen: false};
})();

// ── State push from Python (no reload → keeps the current screen) ──────────
window.pysarApply = function(s){
  STATE = s;
  applyAccent();
  applyI18n();
  renderProfiles();
  renderSets();
  renderSetShortcuts();
  renderHotkeys();
  renderFt();
  if (window.renderDiar) window.renderDiar();
  if (s.import_conflict && window._showImportConflict) window._showImportConflict(s.import_conflict);
  if (s.import_done && window._closeImportPanel) window._closeImportPanel();
  if (s.open_screen) show(s.open_screen);
  if (s.open_hist) V4.selectHist(s.open_hist);
  if (s.notice) flash(s.notice);
  V4.afterApply();
};

applyAccent();
applyI18n();
renderProfiles();
renderSets();
renderSetShortcuts();
renderHotkeys();
renderFt();
V4.init();
</script>
</body>
</html>"""


# ── AppKit/WebKit glue (runtime only) ────────────────────────────────────────


def _apply_dock_icon() -> None:
    """Set the running app's Dock icon to the Pysar mark. Must be called
    *after* switching to a Regular activation policy (the tile is recreated then,
    discarding any icon set earlier while accessory)."""
    from pathlib import Path

    try:
        from AppKit import NSApplication, NSImage

        icns = Path(__file__).resolve().parents[2] / "assets" / "Pysar.icns"
        img = NSImage.alloc().initWithContentsOfFile_(str(icns)) if icns.exists() else None
        if img is not None:
            NSApplication.sharedApplication().setApplicationIconImage_(img)
    except Exception as e:
        print(f"⚠️ could not set Dock icon: {e}")


def _install_main_menu() -> None:
    """Give the app a real menu bar while a window is open.

    A menu-bar agent has no main menu, so when we flip to Regular and show the
    Settings window the *previous* app's menu bar stays drawn at the top — looks
    like a hang. Installing a minimal App + Edit menu replaces it; the Edit menu
    also wires Cmd+C/V/X/A/Z into the text fields (import paste, profile prompt),
    which a WKWebView only gets from the responder chain via these selectors."""
    try:
        from AppKit import NSApp, NSMenu, NSMenuItem

        app = NSApp()
        main = NSMenu.alloc().init()

        app_item = NSMenuItem.alloc().init()
        main.addItem_(app_item)
        app_menu = NSMenu.alloc().init()
        app_item.setSubmenu_(app_menu)
        app_menu.addItemWithTitle_action_keyEquivalent_("Hide Pysar", "hide:", "h")
        app_menu.addItem_(NSMenuItem.separatorItem())
        app_menu.addItemWithTitle_action_keyEquivalent_("Quit Pysar", "terminate:", "q")

        edit_item = NSMenuItem.alloc().init()
        main.addItem_(edit_item)
        edit_menu = NSMenu.alloc().initWithTitle_("Edit")
        edit_item.setSubmenu_(edit_menu)
        for title, sel, key in (
            ("Undo", "undo:", "z"),
            ("Redo", "redo:", "Z"),
            (None, None, None),
            ("Cut", "cut:", "x"),
            ("Copy", "copy:", "c"),
            ("Paste", "paste:", "v"),
            ("Select All", "selectAll:", "a"),
        ):
            if title is None:
                edit_menu.addItem_(NSMenuItem.separatorItem())
            else:
                edit_menu.addItemWithTitle_action_keyEquivalent_(title, sel, key)

        app.setMainMenu_(main)
    except Exception as e:
        print(f"⚠️ could not install main menu: {e}")


def _accent_hex() -> str | None:
    """The user's current macOS accent as an sRGB hex string, or None on failure.

    Resolved at runtime (not cached) so a mid-session accent change is picked up
    the next time the window opens. Cosmetic — any error just falls back to the
    stylesheet default.
    """
    try:
        from AppKit import NSColor, NSColorSpace

        c = NSColor.controlAccentColor().colorUsingColorSpace_(NSColorSpace.sRGBColorSpace())
        r, g, b = (
            round(c.redComponent() * 255),
            round(c.greenComponent() * 255),
            round(c.blueComponent() * 255),
        )
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return None


class SettingsWindow:
    """Lazily-built NSWindow + WKWebView. Reused across opens.

    state_provider() returns a fresh state dict; handlers maps action names (see
    build_html's send() calls) to callables invoked on the main thread.

    The page is loaded once and thereafter updated in place via refresh(), so a
    profile edit/delete/import keeps the user on the Profiles screen.

    All AppKit/WebKit objects are held on `self` so PyObjC doesn't deallocate
    them out from under the running window.
    """

    _WIDTH = 1160
    _HEIGHT = 780
    _MIN_W = 860
    _MIN_H = 580

    def __init__(self, state_provider: Callable[[], dict], handlers: dict[str, Callable]):
        self._state_provider = state_provider
        self._extras = _Extras(self)
        # Window-owned handlers first; the app's own win on any name clash.
        self._handlers = {**self._extras.handlers(), **handlers}
        # 05.12.2026: the WKWebView fills the whole window (titlebar included) and
        # eats mouse-downs, so setMovableByWindowBackground never fires — the author
        # couldn't drag the window by its top. JS reports a press on an empty top
        # area ("win_drag"); we replay the remembered mouse-down into AppKit.
        self._handlers.setdefault("win_drag", self._begin_drag)
        self._last_down = None
        self._down_monitor = None
        self._window = None
        self._webview = None
        self._bridge = None
        self._loaded = False

    def _state(self, fresh: bool = False) -> dict:
        state = self._state_provider()
        accent = _accent_hex()
        if accent:
            state["accent"] = accent
        with contextlib.suppress(Exception):
            self._extras.extend_state(state, fresh=fresh)
        return state

    def show(self, screen: str | None = None, hist_id: str | None = None) -> None:
        """Build (first call) or re-show the window. Must run on the main thread.

        `screen` optionally jumps straight to a drill-in screen ("profiles",
        "hotkeys", "meeting", "enhance", "ft" — all map onto the four sections)
        instead of landing on the first one — e.g.
        "Edit in Settings…" from the profile submenu should open on Profiles,
        not wherever the window happened to be left."""
        first = self._window is None
        if first:
            self._build()
            state = self._state(fresh=True)
            if screen:
                state["open_screen"] = screen
            if hist_id:
                state["open_hist"] = hist_id
            self._webview.loadHTMLString_baseURL_(build_html(state), None)
            self._loaded = True
        elif screen:
            extra = {"open_screen": screen}
            if hist_id:
                extra["open_hist"] = hist_id
            self.refresh(extra=extra, fresh=bool(hist_id))
        else:
            self.refresh()

        from AppKit import NSApp

        # While the window is visible, become a Regular app so it gets a Dock tile,
        # a Cmd-Tab entry and a Stage Manager thumbnail. Reverts on close.
        NSApp().setActivationPolicy_(0)  # NSApplicationActivationPolicyRegular
        _install_main_menu()  # replace the stale menu bar of the previously-active app
        _apply_dock_icon()
        NSApp().activateIgnoringOtherApps_(True)
        if first and not getattr(self, "_restored", False):
            self._window.center()
        with contextlib.suppress(Exception):
            self.apply_theme(self._state_provider().get("ui_theme", "auto"))
        self._window.makeKeyAndOrderFront_(None)

    def show_history(self, path: str | None = None) -> None:
        """Відкрити вікно на Історії й розгорнути картку цього транскрипту
        (шлях до .md). Без шляху чи якщо файлу нема в списку — просто Історія."""
        hid = None
        if path:
            with contextlib.suppress(Exception):
                want = Path(path).resolve()
                for k, v in cached_history(force=True)[1].items():
                    if v.resolve() == want:
                        hid = k
                        break
        self.show("hist", hist_id=hid)

    def apply_theme(self, theme: str) -> None:
        """Force the window (and its WKWebView, which inherits the appearance →
        CSS prefers-color-scheme) to light/dark, or follow macOS when 'auto'."""
        if self._window is None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSAppearance

            name = {"light": "NSAppearanceNameAqua", "dark": "NSAppearanceNameDarkAqua"}.get(theme)
            ap = NSAppearance.appearanceNamed_(name) if name else None
            self._window.setAppearance_(ap)

    def refresh(
        self, notice: str | None = None, extra: dict | None = None, fresh: bool = False
    ) -> None:
        """Push fresh state into the open page (after an edit/delete/import), so
        the front-end re-renders without a reload — the current screen is kept.
        `extra` merges transient one-shot fields (e.g. import_conflict) into the
        pushed state without persisting them anywhere."""
        if not self._loaded or self._webview is None:
            return
        state = self._state(fresh=fresh)
        if notice:
            state["notice"] = notice
        if extra:
            state.update(extra)
        js = f"window.pysarApply({_encode(state)});"
        with contextlib.suppress(Exception):
            self._webview.evaluateJavaScript_completionHandler_(js, None)

    def _build(self) -> None:
        from AppKit import (
            NSBackingStoreBuffered,
            NSMakeRect,
            NSMakeSize,
            NSWindow,
            NSWindowCollectionBehaviorFullScreenNone,
            NSWindowStyleMaskClosable,
            NSWindowStyleMaskFullSizeContentView,
            NSWindowStyleMaskMiniaturizable,
            NSWindowStyleMaskResizable,
            NSWindowStyleMaskTitled,
        )
        from WebKit import WKWebView, WKWebViewConfiguration

        self._bridge = _Bridge.alloc().initWithOwner_(self)

        # Live-update the accent: macOS posts this distributed notification when the
        # user changes the accent/highlight colour. Delivered on the main run loop
        # (where we register), so refresh() — which re-reads controlAccentColor — is
        # safe to call straight from the handler. No need to reopen the window.
        with contextlib.suppress(Exception):
            from Foundation import NSDistributedNotificationCenter

            NSDistributedNotificationCenter.defaultCenter().addObserver_selector_name_object_(
                self._bridge, "accentDidChange:", "AppleColorPreferencesChangedNotification", None
            )

        config = WKWebViewConfiguration.alloc().init()
        config.userContentController().addScriptMessageHandler_name_(self._bridge, "pysarBridge")

        w, h = self._WIDTH, self._HEIGHT
        with contextlib.suppress(Exception):
            from AppKit import NSScreen

            vf = NSScreen.mainScreen().visibleFrame()
            w = max(self._MIN_W, min(w, int(vf.size.width * 0.92)))
            h = max(self._MIN_H, min(h, int(vf.size.height * 0.92)))
        frame = NSMakeRect(0, 0, w, h)
        self._webview = WKWebView.alloc().initWithFrame_configuration_(frame, config)
        with contextlib.suppress(Exception):
            self._webview.setValue_forKey_(False, "drawsBackground")

        style = (
            NSWindowStyleMaskTitled
            | NSWindowStyleMaskClosable
            | NSWindowStyleMaskMiniaturizable
            | NSWindowStyleMaskResizable
            | NSWindowStyleMaskFullSizeContentView
        )
        win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            frame, style, NSBackingStoreBuffered, False
        )
        win.setTitle_("Pysar — Settings")
        win.setContentView_(self._webview)
        win.setReleasedWhenClosed_(False)  # we reuse it; don't let AppKit free it
        with contextlib.suppress(Exception):
            # Traffic lights float over the sidebar (v4 look): transparent titlebar,
            # no title text, drag from any empty background.
            win.setTitlebarAppearsTransparent_(True)
            win.setTitleVisibility_(1)  # NSWindowTitleHidden
            win.setMovableByWindowBackground_(True)
        win.setDelegate_(self._bridge)
        with contextlib.suppress(Exception):
            win.setMinSize_(NSMakeSize(self._MIN_W, self._MIN_H))
        with contextlib.suppress(Exception):
            # Resizable windows get an implicit fullscreen affordance (green-button
            # double-click, drag-to-top) unless explicitly opted out. A settings
            # panel has no reason to go fullscreen.
            win.setCollectionBehavior_(NSWindowCollectionBehaviorFullScreenNone)
        self._window = win
        self._restored = False
        with contextlib.suppress(Exception):
            # remember size and position between launches (NSWindow autosave)
            self._restored = bool(win.setFrameUsingName_("PysarSettingsWindow"))
            win.setFrameAutosaveName_("PysarSettingsWindow")
        self._install_down_monitor()

    def _install_down_monitor(self) -> None:
        """Remember the last left mouse-down inside this window (for win_drag)."""
        if self._down_monitor is not None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSEvent

            def _seen(ev):
                with contextlib.suppress(Exception):
                    if self._window is not None and ev.window() == self._window:
                        self._last_down = ev
                return ev

            self._down_monitor = NSEvent.addLocalMonitorForEventsMatchingMask_handler_(1 << 1, _seen)

    def _begin_drag(self, *_a) -> None:
        ev, win = self._last_down, self._window
        if ev is None or win is None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSEvent
            if NSEvent.pressedMouseButtons() & 1:  # still held → real drag
                win.performWindowDragWithEvent_(ev)


def _make_bridge_class():
    """Defines the Obj-C bridge lazily, so importing this module needs no AppKit.

    One object wears two hats: WKScriptMessageHandler (JS→Python) and
    NSWindowDelegate (reset activation policy on close)."""
    from AppKit import NSObject

    class _BridgeImpl(NSObject):
        def initWithOwner_(self, owner):
            self = objc_super_init(self)
            if self is None:
                return None
            self._owner = owner
            return self

        # WKScriptMessageHandler
        def userContentController_didReceiveScriptMessage_(self, controller, message):
            try:
                dispatch(json.loads(message.body()), self._owner._handlers)
            except Exception as e:  # never let a bad message crash AppKit
                print(f"⚠️ settings bridge: {e}")

        # System accent/highlight colour changed. controlAccentColor still returns
        # the OLD value at the instant the notification fires (AppKit updates it a
        # beat later), so re-read after a short delay rather than immediately.
        def accentDidChange_(self, note):
            with contextlib.suppress(Exception):
                self.performSelector_withObject_afterDelay_("doRefresh:", None, 0.18)

        def doRefresh_(self, _arg):
            with contextlib.suppress(Exception):
                self._owner.refresh()

        # Belt-and-braces: re-read the accent whenever the window regains focus
        # (e.g. the user clicks back from System Settings after changing the
        # colour), so it's correct even if the distributed notification is missed.
        def windowDidBecomeKey_(self, notification):
            with contextlib.suppress(Exception):
                self._owner.refresh()

        # NSWindowDelegate — drop back to an accessory app (no Dock tile) once the
        # settings window closes, restoring the menu-bar-only footprint.
        def windowWillClose_(self, notification):
            with contextlib.suppress(Exception):
                from AppKit import NSApp

                NSApp().setActivationPolicy_(1)  # NSApplicationActivationPolicyAccessory

    return _BridgeImpl


def objc_super_init(obj):
    # objc.super(...).init() equivalent without importing objc at module top.
    import objc

    return objc.super(obj.__class__, obj).init()


# Built on first access (keeps module import AppKit-free for tests).
class _BridgeMeta:
    _cls = None

    def alloc(self):
        if _BridgeMeta._cls is None:
            _BridgeMeta._cls = _make_bridge_class()
        return _BridgeMeta._cls.alloc()


_Bridge = _BridgeMeta()
