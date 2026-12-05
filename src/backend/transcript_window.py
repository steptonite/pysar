"""Live transcript window — floating borderless "island" panel.

A lightweight NSPanel hosting a read-only NSTextView over a blur-vibrancy
background with a subtle border and a corner grip. Meeting/call text is appended
sentence-by-sentence; all UI work is marshalled to the main thread (segments
arrive on a worker thread). The panel floats above everything (including
full-screen video) but stays below the menu bar, never activates the app or
shows a Dock tile, and remembers its frame across sessions via the
*on_frame_change* callback.
"""

import contextlib
import math
import time

_WIDTH = 560
_HEIGHT = 640
_MIN_W = 360
_MIN_H = 140
_RADIUS = 16.0
_STRIP_H = 30  # draggable top strip height
_STOP_H = 20  # stop-button height (its corner radius is half of this — a capsule)
_STOP_INSET = 16  # gap to the island's right edge — must clear the 16pt corner arc
_HEAD_H = 48  # header row: timer, meters, stop, collapse (also the capsule's height)
_FOOT_H = 40  # footer row: copy all, opacity, pin
_STOP_D = 30  # round red stop button
_CAP_W = 392  # capsule width
_COMPACT_H = 190  # «2 lines» window height
_COMPACT_MIN_H = 150
_SILENT_SHOW_SEC = 5.0  # show «sound silent N s» after this long without sound

_DEFAULT_STRINGS = {
    "text": "Text",
    "copyAll": "Copy all",
    "copied": "Copied",
    "onTop": "Always on top",
    "opacity": "Window opacity",
    "compact": "Compact window",
    "collapse": "Collapse",
    "meterSys": "Sound",
    "meterMic": "Me",
    "jump": "↓ Jump to latest · {n} new",
    "silent": "Sound silent for {n} s",
    "draining": "Transcribing the meeting",
    "progressMin": "{done} of {total} min",
    "progressSeg": "{done} of {total} clips",
    "wrapping": "Still writing…",
    "done": "Meeting transcribed",
    "voices": "{n} voices",
    "voices1": "1 voice",
    "openText": "Open text",
    "copy": "Copy",
    "reveal": "Show file",
    "close": "Close",
    "durMin": "{n} min",
}


def _fmt_clock(sec: int) -> str:
    """MM:SS, or H:MM:SS past an hour."""
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _fmt_minutes(v: float) -> str:
    """Whole minutes for ≥ 2 min, one decimal below (never «0 з 1 хв» for 20 s)."""
    return f"{v:.0f}" if v >= 2.0 else f"{v:.1f}".rstrip("0").rstrip(".") or "0"


def _u16(text: str) -> int:
    """Length in UTF-16 units — what NSRange counts (emoji take two)."""
    return len(text.encode("utf-16-le")) // 2


def _glyph_attachment(kind, color_fn, size):
    """Own drawn mono glyph (no emoji / text symbol) as a one-character text
    attachment. kind: dot | star | star_on | sun. color_fn() runs at draw time, so
    the colour follows light/dark appearance."""
    import math

    from AppKit import NSBezierPath, NSImage, NSTextAttachment

    def _draw(rect):
        w, h = rect.size.width, rect.size.height
        cx, cy = w / 2.0, h / 2.0
        c = color_fn()
        c.setFill()
        c.setStroke()
        r = min(w, h) / 2.0 - 1.0
        if kind == "dot":
            NSBezierPath.bezierPathWithOvalInRect_(((cx - r * 0.55, cy - r * 0.55), (r * 1.1, r * 1.1))).fill()
        elif kind in ("star", "star_on"):
            pts = []
            for i in range(10):
                a = -math.pi / 2 + i * math.pi / 5
                rr = r if i % 2 == 0 else r * 0.45
                pts.append((cx + rr * math.cos(a), cy - rr * math.sin(a)))
            p = NSBezierPath.bezierPath()
            p.moveToPoint_(pts[0])
            for q in pts[1:]:
                p.lineToPoint_(q)
            p.closePath()
            p.setLineWidth_(1.2)
            p.setLineJoinStyle_(1)
            p.fill() if kind == "star_on" else p.stroke()
        elif kind == "sun":
            NSBezierPath.bezierPathWithOvalInRect_(((cx - r * 0.38, cy - r * 0.38), (r * 0.76, r * 0.76))).fill()
            p = NSBezierPath.bezierPath()
            p.setLineWidth_(1.3)
            p.setLineCapStyle_(1)
            for i in range(8):
                a = i * math.pi / 4
                p.moveToPoint_((cx + r * 0.62 * math.cos(a), cy + r * 0.62 * math.sin(a)))
                p.lineToPoint_((cx + r * math.cos(a), cy + r * math.sin(a)))
            p.stroke()
        return True

    img = NSImage.imageWithSize_flipped_drawingHandler_((size, size), False, _draw)
    att = NSTextAttachment.alloc().init()
    att.setImage_(img)
    att.setBounds_(((0.0, -2.0), (size, size)))
    return att


def _glyph_string(kind, color_fn, size, attrs=None):
    from Foundation import NSAttributedString, NSMutableAttributedString

    s = NSMutableAttributedString.alloc().initWithAttributedString_(
        NSAttributedString.attributedStringWithAttachment_(_glyph_attachment(kind, color_fn, size))
    )
    if attrs:
        s.addAttributes_range_(attrs, (0, s.length()))
    return s


def _mk_label(text="", size=13.0, weight=0.0, mono=False, secondary=False):
    from AppKit import NSColor, NSFont, NSTextField

    f = NSTextField.labelWithString_(text)
    font = (
        NSFont.monospacedDigitSystemFontOfSize_weight_(size, weight)
        if mono
        else NSFont.systemFontOfSize_weight_(size, weight)
    )
    f.setFont_(font)
    f.setTextColor_(NSColor.secondaryLabelColor() if secondary else NSColor.labelColor())
    f.setLineBreakMode_(4)  # truncate tail
    f.sizeToFit()
    return f


def _main_async(fn) -> None:
    """Run ``fn`` on the main thread (AppKit is not thread-safe; segments arrive on
    the transcription worker)."""
    def _safe():
        # An exception escaping a PyObjC callback becomes an NSException → the app
        # aborts (04.12.2026: «Record meeting» crashed). Log, never propagate.
        try:
            fn()
        except Exception as e:
            print(f"⚠️ island main-queue callback failed: {type(e).__name__}: {e}")

    try:
        import libdispatch

        libdispatch.dispatch_async(libdispatch.dispatch_get_main_queue(), _safe)
    except Exception:
        _safe()



def _glass_effect_class():
    """NSGlassEffectView (macOS 26+) or None → the caller falls back to the masked
    NSVisualEffectView blur."""
    try:
        import objc

        return objc.lookUpClass("NSGlassEffectView")
    except Exception:
        return None

class TranscriptWindow:
    """NSPanel + NSTextView. ``show()`` / ``hide()`` / ``append()`` / ``clear()`` —
    all are safe to call from any thread (UI work is marshalled to the main queue)."""

    # 04.12 вильот на «Записати зустріч»: set_on_top() до _build_chrome() →
    # AttributeError '_ontop_btn' → NSException → Abort. Віджети за замовчуванням None.
    _chev_btn = None
    _close_btn = None
    _compact_btn = None
    _copy2_btn = None
    _copy_btn = None
    _divider = None
    _dot = None
    _foot_line = None
    _jump_btn = None
    _m_fill = None
    _m_label = None
    _m_track = None
    _ontop_btn = None
    _open_btn = None
    _phase_icon = None
    _progress_fill = None
    _progress_track = None
    _reveal_btn = None
    _silence = None
    _silence_label = None
    _slider = None
    _sub_label = None
    _sun = None
    _text_btn = None
    _timer_label = None
    _title_label = None

    def __init__(self, title: str = "Pysar — Transcript", on_frame_change=None, on_stop=None):
        self._title = title
        self._window = None
        self._textview = None
        self._delegate = None
        # Stop control. The island used to have no way out at all: the only stop
        # lived in the menu-bar item, which on a crowded menu bar can sit hidden
        # behind the notch — a tester could start a capture and then not reach the
        # control that ends it (17.08.2026). The button is that missing exit.
        self._on_stop = on_stop  # callable() or None
        self._stop_button = None
        self._stop_target = None
        self._stopping = False
        self._stop_labels = {"stop": "Stop", "stopping": "Stopping…"}
        self._on_top = True  # pinned above everything (the old always-high behaviour)
        self._labels: dict[str, str] = {"sys": "System", "mic": "You"}
        self._last_source: str | None = None
        self._saved_frame: dict | None = None
        self._on_frame_change = on_frame_change  # callable(dict) or None
        self._opacity = 1.0  # backing solidity (liquid-glass slider, 0.0–1.0; the
        # Settings UI shows/sends the inverse — "transparency" — see settings_window.py)
        self._glass = None  # NSGlassEffectView (macOS 26) or NSVisualEffectView fallback
        self._fill = None  # tint underlay below the text; its alpha = the slider value
        self._wake_obs = None  # NSWorkspace notification observer token
        self._appearance_obs = None  # system dark/light change observer token
        self._theme = "auto"  # "auto" | "light" | "dark" — applied on every (re)build too
        self._grip_lines = []  # CAShapeLayers of the corner grip (re-stroked per theme)
        self._content = None  # the view we add subviews to (inside the glass, not the window)
        # ── 04.12.2026 island: capsule ↔ full, phases, meters, marks ──
        self._s = dict(_DEFAULT_STRINGS)
        self._mode = "full"  # "capsule" | "full" (show() always opens as a capsule)
        self._phase = "live"  # "live" | "draining" | "done"
        self._compact = False
        self._full_frame = None  # NSRect of the expanded window (what we persist)
        self._animating = False
        self._t0 = None
        self._timer = None
        self._levels = (0.0, 0.0)
        self._shown_levels = (0.0, 0.0)
        self._status_provider = None
        self._on_top_change = None
        self._on_opacity_change = None
        self._on_marks_change = None
        self._silence_on = False
        self._unread = 0
        self._blocks: list[dict] = []
        self._progress = (0.0, 0.0, "min")
        self._done: dict = {}
        self._next_tag = 100
        self._action_target = None
        self._head = None
        self._foot = None
        self._scroll = None
        self._grip_view = None
        self._clip_obs = None

    # ── public API ────────────────────────────────────────────────────────────
    def show(self, title: str | None = None, since: float | None = None) -> None:
        """`since` = wall-clock start of the running meeting: a window opened in the
        middle of a recording keeps counting from the real start."""
        if title:
            self._title = title

        def _go():
            if self._window is None:
                self._build()
            # A fresh capture always opens on the live (not draining) capsule —
            # the window object is reused across sessions.
            self._stopping = False
            self._phase = "live"
            self._unread = 0
            self._t0 = time.monotonic() - (max(0.0, time.time() - since) if since else 0.0)
            # The remembered frame is the FULL (expanded) size; the capsule hangs
            # from its top edge, centred on it.
            full = self._full_rect_from_saved()
            self._full_frame = full
            self._mode = "capsule"
            self._compact = False
            cap = self._capsule_rect_for(full)
            self._set_limits("capsule")
            self._apply_radius(_HEAD_H / 2.0)
            with contextlib.suppress(Exception):
                self._window.setFrame_display_(cap, True)
            self._apply_stop_state()
            self._apply_phase_visibility()
            self._relayout()
            self._apply_level()
            with contextlib.suppress(Exception):
                from AppKit import (
                    NSWindowCollectionBehaviorCanJoinAllSpaces,
                    NSWindowCollectionBehaviorFullScreenAuxiliary,
                    NSWindowCollectionBehaviorStationary,
                )

                self._window.setCollectionBehavior_(
                    NSWindowCollectionBehaviorCanJoinAllSpaces
                    | NSWindowCollectionBehaviorFullScreenAuxiliary
                    | NSWindowCollectionBehaviorStationary
                )
            # Bring the panel to front WITHOUT activating the app or stealing focus.
            with contextlib.suppress(Exception):
                self._window.orderFrontRegardless()
            self._start_timer()

        _main_async(_go)

    def hide(self) -> None:
        def _go():
            self._stop_timer()
            if self._window:
                with contextlib.suppress(Exception):
                    self._window.orderOut_(None)

        _main_async(_go)

    def is_shown(self) -> bool:
        w = self._window
        try:
            return bool(w is not None and w.isVisible())
        except Exception:
            return False

    # ── strings / callbacks the owner pushes in ───────────────────────────────
    def set_strings(self, strings: dict[str, str]) -> None:
        """Localized captions (the window outlives a language switch). Keys are the
        short names in ``_DEFAULT_STRINGS``; unknown keys are ignored."""
        if strings:
            self._s.update({k: v for k, v in strings.items() if k in _DEFAULT_STRINGS and v})
        _main_async(self._apply_strings)

    def set_status_provider(self, fn) -> None:
        """``fn() -> (sys_level, mic_level, silent_seconds | None)``, polled ~10×/s
        on the main thread while the island is on screen (cheap reads only)."""
        self._status_provider = fn

    def set_on_top_change(self, fn) -> None:
        self._on_top_change = fn

    def set_on_opacity_change(self, fn) -> None:
        self._on_opacity_change = fn

    def set_on_marks_change(self, fn) -> None:
        """``fn(list[dict])`` — the full list of «important» lines, on every toggle."""
        self._on_marks_change = fn

    # ── stop control ──────────────────────────────────────────────────────────
    def set_stop_labels(self, stop: str, stopping: str) -> None:
        """Localized button captions (tooltips now — the button is a round glyph)."""
        self._stop_labels = {"stop": stop, "stopping": stopping}
        _main_async(self._apply_stop_state)

    def set_stopping(self, on: bool) -> None:
        """Switch into the draining phase (progress + transcript stay visible). The
        stop itself can take up to a minute (the queue has to finish transcribing
        what was already said); until this existed the island just sat there
        unchanged and the click read as ignored."""
        self._stopping = bool(on)

        def _go():
            if on:
                self._phase = "draining"
                self._stop_timer()
                if self._mode != "full":
                    self._set_mode("full")
            elif self._phase == "draining":
                self._phase = "live"
            self._apply_stop_state()
            self._apply_phase_visibility()
            self._relayout()

        _main_async(_go)

    def set_progress(self, done: float, total: float, unit: str = "min") -> None:
        """Drain progress: «done of total» (minutes of audio, or clips as a fallback)."""
        self._progress = (float(done), float(total), unit)
        _main_async(self._apply_progress)

    def finish(self, duration_s: float | None, voices: int | None, path: str | None) -> None:
        """After the drain: the card «done» (duration, voice count, three actions)."""
        self._done = {"duration": duration_s, "voices": voices, "path": path}

        def _go():
            self._stopping = False
            self._phase = "done"
            self._stop_timer()
            self._apply_stop_state()
            self._apply_phase_visibility()
            self._apply_done_text()
            self._relayout()

        _main_async(_go)

    def set_on_open_text(self, fn) -> None:
        """Колбек «Відкрити текст»: fn(path) → Історія Писаря (не мініредактор)."""
        self._on_open_text = fn

    def set_done_voices(self, voices: int | None, path: str | None = None, turns=None) -> None:
        """The diarization finished later: update the card and, when `turns`
        ([{who, t, text}]) is given, re-render the island with the new voices."""
        self._done["voices"] = voices
        if path:
            self._done["path"] = path

        def _go():
            if turns:
                self._rerender_turns(turns)
            if self._phase == "done":
                self._apply_done_text()
                self._relayout()

        _main_async(_go)

    def _rerender_turns(self, turns) -> None:
        """Перемалювати текст острова з розділеного транскрипту (зірочки скидаються)."""
        if self._textview is None:
            return
        with contextlib.suppress(Exception):
            self._textview.setString_("")
            self._last_source = None
            self._blocks = []
            self._unread = 0
            self._no_reveal = True  # перемальовка — миттєво, без «слово за словом»
            for t in turns:
                who = (t.get("who") or "").strip()
                key = "spk:" + who if who else None
                if key:
                    self._labels[key] = who
                from ..history import fmt_clock

                clock = fmt_clock(t.get("t") or "")
                self._append_main(t.get("text", ""), key, clock)
            self._no_reveal = False

    def _apply_stop_state(self) -> None:
        btn = self._stop_button
        if btn is None:
            return
        with contextlib.suppress(Exception):
            stopping = self._stopping or self._phase != "live"
            text = self._stop_labels.get("stopping" if self._stopping else "stop", "")
            btn.setEnabled_(not stopping)
            btn.setToolTip_(text)
            with contextlib.suppress(Exception):
                btn._paint()  # enabled/disabled changes the fill too

    def set_levels(self, sys_level: float, mic_level: float) -> None:
        """Push meter levels (0..1) from any thread; drawn on the next tick."""
        self._levels = (float(sys_level), float(mic_level))

    def set_on_top(self, on: bool) -> None:
        """Pin above everything (screen-saver level) or only float (status level)."""
        self._on_top = bool(on)
        _main_async(self._apply_level)
        _main_async(self._apply_ontop_button)

    def _apply_level(self) -> None:
        if self._window is None:
            return
        with contextlib.suppress(Exception):
            # Pinned: above EVERYTHING, including other apps' full-screen video —
            # that needs the very high screen-saver level. The menu-bar overlap (a
            # separate bug) is solved by clamping the frame into visibleFrame (see
            # _clamp_to_visible): a high level can't draw over the menu bar if the
            # window is never positioned in that region. Unpinned: an ordinary
            # floating panel (above normal windows, below full-screen video).
            try:
                from AppKit import NSFloatingWindowLevel, NSScreenSaverWindowLevel

                level = NSScreenSaverWindowLevel if self._on_top else NSFloatingWindowLevel
            except ImportError:
                from AppKit import NSStatusWindowLevel

                level = NSStatusWindowLevel
            self._window.setLevel_(level)

    def _install_wake_observer(self) -> None:
        """Re-apply the panel's level/collection-behaviour after the Mac wakes.

        The island persists across a whole recording session (unlike the HUD pill,
        which is rebuilt each take) — WindowServer silently stops honouring a
        high-level panel's orderFront after sleep/wake, so without this the island
        shows then immediately vanishes until an app restart. Registers once; the
        handler only acts if the panel is currently visible."""
        if self._wake_obs is not None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSWorkspace

            def _on_wake(_note) -> None:
                def _go() -> None:
                    with contextlib.suppress(Exception):
                        if self._window is not None and self._window.isVisible():
                            self._apply_level()
                            from AppKit import (
                                NSWindowCollectionBehaviorCanJoinAllSpaces,
                                NSWindowCollectionBehaviorFullScreenAuxiliary,
                                NSWindowCollectionBehaviorStationary,
                            )

                            self._window.setCollectionBehavior_(
                                NSWindowCollectionBehaviorCanJoinAllSpaces
                                | NSWindowCollectionBehaviorFullScreenAuxiliary
                                | NSWindowCollectionBehaviorStationary
                            )
                            self._window.orderFrontRegardless()

                _main_async(_go)

            nc = NSWorkspace.sharedWorkspace().notificationCenter()
            self._wake_obs = nc.addObserverForName_object_queue_usingBlock_(
                "NSWorkspaceDidWakeNotification", None, None, _on_wake
            )

    def _install_appearance_observer(self) -> None:
        """Re-resolve text/glass colours when the *system* flips light/dark.

        This borderless, non-activating NSPanel doesn't reliably repaint dynamic
        NSColors (labelColor, windowBackgroundColor) on its own when macOS toggles
        appearance live — same class of gap as the sleep/wake bug above, just for
        theme instead of level/collection-behaviour. Without this, text built (or
        last repainted) under one appearance stays that colour even after the
        system — and the island's own glass tint — has visibly moved to the other,
        e.g. dark labelColor text sitting on a now-dark glass background."""
        if self._appearance_obs is not None:
            return
        with contextlib.suppress(Exception):
            from Foundation import NSDistributedNotificationCenter

            def _on_change(_note) -> None:
                _main_async(self._apply_theme_now)

            dnc = NSDistributedNotificationCenter.defaultCenter()
            self._appearance_obs = dnc.addObserverForName_object_queue_usingBlock_(
                "AppleInterfaceThemeChangedNotification", None, None, _on_change
            )

    def set_opacity(self, value) -> None:
        """Liquid-glass control: how *solid* the island's backing is.

        Unlike a window-wide ``alphaValue`` (which would also fade the text), this
        drives only a tint underlay that sits *below* the text. At 1.0 the backing is
        a solid themed panel; toward 0.0 it thins out to full glass (the desktop
        refracting through it) — while the text stays fully crisp; the native
        `NSGlassEffectView` itself keeps the island visible even with no tint at all.
        Clamped to [0.0, 1.0]. Applies live."""
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        v = max(0.0, min(1.0, v))
        self._opacity = v
        _main_async(self._apply_transp)

    def _apply_transp(self) -> None:
        """Paint the tint underlay at ``self._opacity`` and, on real glass, add a
        faint milk tint so the body stays legible at high transparency. The window
        background colour is resolved under the panel's *current* appearance so a
        light/dark switch repaints with the right colour (CALayer freezes it
        otherwise)."""
        if self._fill is None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSColor, NSColorSpace

            v = self._opacity

            def paint():
                with contextlib.suppress(Exception):
                    c = NSColor.windowBackgroundColor().colorUsingColorSpace_(
                        NSColorSpace.sRGBColorSpace()
                    )
                    self._fill.layer().setBackgroundColor_(
                        NSColor.colorWithRed_green_blue_alpha_(
                            c.redComponent(), c.greenComponent(), c.blueComponent(), 0.42 * v
                        ).CGColor()
                    )
                    glass = self._glass
                    if glass is not None and hasattr(glass, "setTintColor_"):
                        is_dark = "Dark" in str(glass.effectiveAppearance().name())
                        base = 0.0 if is_dark else 1.0
                        a = 0.05 + 0.06 * (1.0 - v)  # glassier → a touch more milk
                        glass.setTintColor_(NSColor.colorWithWhite_alpha_(base, a))

            ap = self._glass.effectiveAppearance() if self._glass is not None else None
            if ap is not None and hasattr(ap, "performAsCurrentDrawingAppearance_"):
                ap.performAsCurrentDrawingAppearance_(paint)
            else:
                paint()

    def apply_theme(self, theme: str) -> None:
        """Force the island to light/dark, or follow macOS when 'auto' — mirrors
        SettingsWindow.apply_theme. Without this the panel only ever tracked the
        real system appearance, ignoring the app's manual theme override, so text
        and glass tint stayed on the wrong side of a forced dark/light setting.
        Stores the choice even if the panel isn't built yet, so a later `show()`
        (which calls `_build()`) starts on the right appearance from frame one —
        not just "whatever the window happened to inherit that first paint"."""
        self._theme = theme if theme in ("auto", "light", "dark") else "auto"
        _main_async(self._apply_theme_now)

    def _apply_theme_now(self) -> None:
        """Must run on the main thread (via `_main_async` or from `_build`, which
        is itself always called on the main thread)."""
        if self._window is None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSApp, NSAppearance, NSAppearanceNameAqua, NSAppearanceNameDarkAqua

            name = {"light": NSAppearanceNameAqua, "dark": NSAppearanceNameDarkAqua}.get(
                self._theme
            )
            if name is None:
                # "auto" — don't just clear the override and hope AppKit inherits
                # it live; explicitly mirror the *current* system appearance, since
                # this panel doesn't reliably re-resolve dynamic colours on its own
                # (see _install_appearance_observer for the live-toggle half of it).
                sys_ap = NSApp.effectiveAppearance()
                name = (
                    sys_ap.bestMatchFromAppearancesWithNames_(
                        [NSAppearanceNameAqua, NSAppearanceNameDarkAqua]
                    )
                    or NSAppearanceNameAqua
                )
            self._window.setAppearance_(NSAppearance.appearanceNamed_(name))
        # Re-paint the tint/glass and the grip under the new appearance right away.
        self._apply_transp()
        self._apply_grip_color()
        self._restyle()

    def _apply_grip_color(self) -> None:
        """Re-stroke the corner-grip lines under the panel's current appearance.

        CAShapeLayer strokes are static CGColors, so they must be re-resolved on
        every theme change — labelColor at low alpha reads on both glass sides,
        where the old frozen white was invisible on the light theme."""
        if not self._grip_lines or self._window is None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSColor

            out = {}

            def make():
                out["c"] = NSColor.labelColor().colorWithAlphaComponent_(0.26).CGColor()

            ap = self._window.effectiveAppearance()
            if hasattr(ap, "performAsCurrentDrawingAppearance_"):
                ap.performAsCurrentDrawingAppearance_(make)
            else:
                make()
            for line in self._grip_lines:
                line.setStrokeColor_(out["c"])

    def set_frame(self, frame: dict | None) -> None:
        """Store a frame; apply immediately if the panel already exists."""
        self._saved_frame = frame
        # Only the expanded window applies a stored frame live; in capsule mode it
        # is just remembered (the capsule hangs from the frame's top edge on show()).
        if self._window is None or not frame or self._mode != "full" or self._compact:
            return

        def _go():
            with contextlib.suppress(Exception):
                from AppKit import NSMakeRect

                rect = NSMakeRect(
                    frame.get("x", 0),
                    frame.get("y", 0),
                    frame.get("w", _WIDTH),
                    frame.get("h", _HEIGHT),
                )
                rect = self._clamp_to_visible(rect)
                self._window.setFrame_display_(rect, True)

        _main_async(_go)

    def append(self, text: str, source: str | None = None, ts=None) -> None:
        text = (text or "").strip()
        if not text:
            return
        from datetime import datetime

        clock = (ts or datetime.now()).strftime("%H:%M")
        _main_async(lambda: self._append_main(text, source, clock))

    def clear(self) -> None:
        _main_async(self._clear_main)

    def set_source_labels(self, labels: dict[str, str]) -> None:
        """Update the display labels for each source (e.g. ``{"sys": "Them", "mic": "You"}``)."""
        if labels:
            self._labels.update({k: v for k, v in labels.items() if v})

    # ── frame persistence helpers ─────────────────────────────────────────────
    def _emit_frame(self, frame_dict: dict) -> None:
        if self._on_frame_change is not None:
            with contextlib.suppress(Exception):
                self._on_frame_change(frame_dict)

    def _default_frame(self):
        """Top-right of the main screen with a 24 px inset, clamped to the visible area."""
        from AppKit import NSMakeRect, NSScreen

        screen = NSScreen.mainScreen()
        if screen is None:
            return NSMakeRect(120, 120, _WIDTH, _HEIGHT)
        visible = screen.visibleFrame()
        x = visible.origin.x + visible.size.width - _WIDTH - 24
        y = visible.origin.y + visible.size.height - _HEIGHT - 24
        if x < visible.origin.x:
            x = visible.origin.x
        if y < visible.origin.y:
            y = visible.origin.y
        return NSMakeRect(x, y, _WIDTH, _HEIGHT)

    def _clamp_to_visible(self, rect, min_w=_MIN_W, min_h=_MIN_H):
        """Keep *rect* inside the main screen's visible area (below menu bar, beside Dock)."""
        from AppKit import NSMakeRect, NSScreen

        screen = NSScreen.mainScreen()
        if screen is None:
            return rect
        vis = screen.visibleFrame()
        w = min(max(rect.size.width, min_w), vis.size.width)
        h = min(max(rect.size.height, min_h), vis.size.height)
        x = max(vis.origin.x, min(rect.origin.x, vis.origin.x + vis.size.width - w))
        y = max(vis.origin.y, min(rect.origin.y, vis.origin.y + vis.size.height - h))
        return NSMakeRect(x, y, w, h)

    # ── main-thread bodies ──────────────────────────────────────────────────────
    def _append_main(self, text: str, source: str | None, clock: str = "") -> None:
        if self._textview is None:
            return
        with contextlib.suppress(Exception):
            from AppKit import (
                NSAttributedString,
                NSColor,
                NSFont,
                NSFontAttributeName,
                NSForegroundColorAttributeName,
                NSLinkAttributeName,
                NSMutableParagraphStyle,
                NSParagraphStyleAttributeName,
            )
            from Foundation import NSURL, NSMakeRange

            follow = self._at_bottom()  # decided BEFORE the text grows
            storage = self._textview.textStorage()

            # Header before every block. ONE accent: the coloured dot carries the
            # speaker identity; the "name · time" text stays a quiet secondary grey
            # so the transcript body reads first. Generous space before each block
            # separates speakers; the header sits tight against its own body.
            para = NSMutableParagraphStyle.alloc().init()
            para.setParagraphSpacingBefore_(16.0)
            # "Them" is a neutral grey, "You" the teal accent (the 04.12 mock).
            color_map = {"sys": NSColor.systemGrayColor(), "mic": NSColor.systemTealColor()}
            dot_color = color_map.get(source, NSColor.systemGrayColor())
            dot_attrs = {
                NSFontAttributeName: NSFont.boldSystemFontOfSize_(12.5),
                NSForegroundColorAttributeName: dot_color,
                NSParagraphStyleAttributeName: para,
            }
            meta_attrs = {
                NSFontAttributeName: NSFont.systemFontOfSize_(12.0),
                NSForegroundColorAttributeName: NSColor.secondaryLabelColor(),
                NSParagraphStyleAttributeName: para,
            }
            label = self._labels.get(source, source) if source is not None else ""
            meta_text = " " + (label + " · " + clock if source is not None else clock)
            storage.appendAttributedString_(
                _glyph_string("dot", lambda c=dot_color: c, 10.0, {NSParagraphStyleAttributeName: para})
            )
            storage.appendAttributedString_(
                NSAttributedString.alloc().initWithString_attributes_(meta_text, meta_attrs)
            )
            # The «important» star: a link, so a click reaches the text-view delegate.
            idx = len(self._blocks)
            link = NSURL.URLWithString_(f"pysar-star:{idx}")
            storage.appendAttributedString_(
                NSAttributedString.alloc().initWithString_attributes_("  ", meta_attrs)
            )
            star_loc = storage.length()
            star_attrs = {
                NSFontAttributeName: NSFont.systemFontOfSize_(13.0),
                NSForegroundColorAttributeName: NSColor.tertiaryLabelColor(),
                NSParagraphStyleAttributeName: para,
                NSLinkAttributeName: link,
            }
            storage.appendAttributedString_(
                _glyph_string(
                    "star", NSColor.tertiaryLabelColor, 13.0,
                    {NSParagraphStyleAttributeName: para, NSLinkAttributeName: link},
                )
            )
            storage.appendAttributedString_(
                NSAttributedString.alloc().initWithString_attributes_("\n", meta_attrs)
            )
            self._last_source = source

            # Append the body with explicit neutral attributes — only the dot is
            # coloured; the spoken text stays in the primary label colour. A single
            # trailing newline keeps the header close to its body.
            body_attrs = {
                NSFontAttributeName: NSFont.systemFontOfSize_(14.0),
                NSForegroundColorAttributeName: NSColor.labelColor(),
            }
            body_start = storage.length()
            body_str = NSAttributedString.alloc().initWithString_attributes_(
                text + "\n", body_attrs
            )
            storage.appendAttributedString_(body_str)
            self._blocks.append(
                {
                    "clock": clock,
                    "source": source,
                    "label": label,
                    "text": text,
                    "important": False,
                    "star_loc": star_loc,
                    "body_loc": body_start,
                    "body_len": _u16(text),
                    "link": link,
                }
            )
            if follow:
                self._textview.scrollRangeToVisible_(NSMakeRange(storage.length(), 0))
            else:
                self._unread += 1
                self._update_jump()

            # Reveal the body word-by-word (live-transcription feel); header instant.
            self._reveal_words(body_start, text, body_attrs.get(NSForegroundColorAttributeName))

    def _reveal_words(self, base_start: int, text: str, base_color=None) -> None:
        """Reveal the appended body word-by-word with a short staggered micro-fade,
        for a live-transcription feel (à la Otter / Granola). The header stays
        instant. Honours the system "Reduce Motion" setting (text appears at once).
        Pure dispatch_after scheduling over fixed ranges — it never scans storage or
        blocks the main thread, and the total reveal is capped (~0.5 s + tail) so a
        long segment can't crawl."""
        if self._textview is None or not text or getattr(self, "_no_reveal", False):
            return
        with contextlib.suppress(Exception):
            import re

            from AppKit import NSColor, NSForegroundColorAttributeName, NSWorkspace
            from Foundation import NSMakeRange

            storage = self._textview.textStorage()
            if base_color is None:
                base_color = self._textview.textColor() or NSColor.labelColor()

            if NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceMotion():
                return  # reduced motion → leave the text at full opacity

            words = [(m.start(), m.end() - m.start()) for m in re.finditer(r"\S+", text)]
            if not words:
                return

            # colorWithAlphaComponent_ FREEZES a dynamic colour (labelColor) to
            # whatever appearance is current at CALL time — verified: the result
            # resolves identically under light and dark. So the intermediate fade
            # colours must be resolved under the PANEL's own appearance, and the
            # final step must restore the ORIGINAL dynamic colour — otherwise every
            # revealed word keeps that frozen colour forever and ignores any later
            # theme change (this, not window appearance, was the black-text-on-dark
            # / white-text-on-light bug: the reveal repainted correct dynamic text
            # with a frozen snapshot one frame later).
            ap = self._window.effectiveAppearance() if self._window is not None else None

            def frozen_faded(alpha):
                out = {}

                def make():
                    out["c"] = base_color.colorWithAlphaComponent_(alpha)

                if ap is not None and hasattr(ap, "performAsCurrentDrawingAppearance_"):
                    ap.performAsCurrentDrawingAppearance_(make)
                else:
                    make()
                return out["c"]

            # Hide the whole body up-front, then fade each word in on a stagger.
            full_rng = NSMakeRange(base_start, len(text))
            storage.addAttribute_value_range_(
                NSForegroundColorAttributeName, frozen_faded(0.0), full_rng
            )

            n = len(words)
            stagger = min(0.022, 0.5 / n)  # cap total reveal duration
            micro = (0.40, 0.72, 1.0)  # quick per-word ramp (no hard pop)
            micro_delay = 0.03
            micro_colors = [base_color if a >= 1.0 else frozen_faded(a) for a in micro]

            def ramp(rng, color):
                with contextlib.suppress(Exception):
                    storage.addAttribute_value_range_(NSForegroundColorAttributeName, color, rng)

            try:
                import libdispatch

                for i, (off, ln) in enumerate(words):
                    rng = NSMakeRange(base_start + off, ln)
                    for j, c in enumerate(micro_colors):
                        delay = i * stagger + j * micro_delay
                        when = libdispatch.dispatch_time(
                            libdispatch.DISPATCH_TIME_NOW, int(delay * 1e9)
                        )
                        libdispatch.dispatch_after(
                            when,
                            libdispatch.dispatch_get_main_queue(),
                            lambda r=rng, cc=c: ramp(r, cc),
                        )
            except Exception:
                ramp(full_rng, base_color)  # no libdispatch → just show it

    def _clear_main(self) -> None:
        if self._textview is None:
            return
        with contextlib.suppress(Exception):
            self._textview.setString_("")
            self._last_source = None
            self._blocks = []
            self._unread = 0
            self._phase = "live"
            self._done = {}
            self._progress = (0.0, 0.0, "min")
            self._shown_levels = (0.0, 0.0)
            self._silence_on = False

    # ── chrome: header (timer, meters, stop, collapse), footer, side widgets ──
    def _reg(self, fn) -> int:
        """Register a click handler on the shared target; returns the tag to put on
        the control (handlers get the sender)."""
        self._next_tag += 1
        self._action_target._handlers[self._next_tag] = fn
        return self._next_tag

    def _make_button(self, fn, title="", symbol=None, size=12.0, weight=0.23, tint=None, h=26.0):
        """A capsule-painted button (hover/press aware). *tint* = (r, g, b, a) fill."""
        from AppKit import NSImage, NSImageSymbolConfiguration, NSMakeRect

        btn = _StopButton.alloc().initWithFrame_(NSMakeRect(0, 0, h, h))
        btn.setBordered_(False)
        btn.setWantsLayer_(True)
        btn.setTarget_(self._action_target)
        btn.setAction_("act:")
        btn.setTag_(self._reg(fn))
        btn._tint = tint
        btn._title_size = size
        btn._title_weight = weight
        if symbol:
            img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(symbol, None)
            if img is not None:
                cfg = NSImageSymbolConfiguration.configurationWithPointSize_weight_scale_(
                    size, 5, 1
                )
                with contextlib.suppress(Exception):
                    img = img.imageWithSymbolConfiguration_(cfg)
                btn.setImage_(img)
                btn.setImageScaling_(0)
                if title:
                    from AppKit import NSImageLeft

                    btn.setImagePosition_(NSImageLeft)
                    with contextlib.suppress(Exception):
                        btn.setImageHugsTitle_(True)
                else:
                    from AppKit import NSImageOnly

                    btn.setImagePosition_(NSImageOnly)
        self._set_button_title(btn, title)
        return btn

    def _set_button_title(self, btn, title: str, color=None) -> None:
        from AppKit import (
            NSCenterTextAlignment,
            NSColor,
            NSFont,
            NSFontAttributeName,
            NSForegroundColorAttributeName,
            NSMutableParagraphStyle,
            NSParagraphStyleAttributeName,
        )
        from Foundation import NSAttributedString

        para = NSMutableParagraphStyle.alloc().init()
        para.setAlignment_(NSCenterTextAlignment)
        # Accent chips are light teal: dark ink reads on them in both themes.
        col = color or (
            NSColor.colorWithSRGBRed_green_blue_alpha_(0.03, 0.13, 0.15, 1.0)
            if getattr(btn, "_tint", None)
            else NSColor.labelColor()
        )
        attrs = {
            NSFontAttributeName: NSFont.systemFontOfSize_weight_(
                getattr(btn, "_title_size", 12.0), getattr(btn, "_title_weight", 0.23)
            ),
            NSForegroundColorAttributeName: col,
            NSParagraphStyleAttributeName: para,
        }
        btn.setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(title, attrs))
        with contextlib.suppress(Exception):
            btn.setContentTintColor_(col)

    def _fit(self, btn, h=26.0, pad=24.0, min_w=None) -> float:
        """Width for a button from its caption (+ glyph); returns it."""
        t = btn.attributedTitle()
        w = float(t.size().width) if t is not None and t.length() else 0.0
        if btn.image() is not None:
            w += 18.0 if w else 0.0
            if not w:
                return h  # glyph-only → a circle
        w = w + pad + 8.0
        return max(w, min_w or h)

    def _build_chrome(self, content) -> None:
        from AppKit import (
            NSColor,
            NSImageView,
            NSMakeRect,
            NSSlider,
            NSView,
            NSViewMaxYMargin,
            NSViewMinYMargin,
            NSViewWidthSizable,
        )

        self._action_target = _ActionTarget.alloc().init()
        self._action_target._handlers = {}
        self._action_target._owner = self
        W = content.bounds().size.width
        H = content.bounds().size.height

        # Header: a drag strip that also hosts the controls (children get the clicks).
        head = _DragStrip.alloc().initWithFrame_(NSMakeRect(0, H - _HEAD_H, W, _HEAD_H))
        head.setAutoresizingMask_(NSViewWidthSizable | NSViewMinYMargin)
        head.setWantsLayer_(True)
        self._head = head

        def plain(color_attr=None):
            v = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 10, 10))
            v.setWantsLayer_(True)
            return v

        self._dot = plain()
        self._dot.layer().setCornerRadius_(4.0)
        self._timer_label = _mk_label("00:00", 15.0, 0.3, mono=True)
        self._m_label = [_mk_label("", 11.0, 0.0, secondary=True) for _ in range(2)]
        self._m_track = [plain() for _ in range(2)]
        self._m_fill = [plain() for _ in range(2)]
        for tr in self._m_track:
            tr.layer().setCornerRadius_(2.0)
        for fl in self._m_fill:
            fl.layer().setCornerRadius_(2.0)
            fl.layer().setBackgroundColor_(NSColor.systemGreenColor().CGColor())
        self._phase_icon = NSImageView.alloc().initWithFrame_(NSMakeRect(0, 0, 22, 22))
        self._title_label = _mk_label("", 14.0, 0.4)
        self._sub_label = _mk_label("", 12.0, 0.0, secondary=True)
        self._divider = plain()
        self._progress_track = plain()
        self._progress_fill = plain()

        # Stop: a round red button (the same _StopTarget path as before).
        self._stop_target = _StopTarget.alloc().init()
        self._stop_target._owner = self
        stop = self._make_button(
            lambda s: None, "", "stop.fill", size=11.0, tint=(1.0, 0.27, 0.23, 1.0), h=_STOP_D
        )
        stop.setTarget_(self._stop_target)
        stop.setAction_("stopClicked:")
        self._set_button_title(stop, "", NSColor.whiteColor())  # white glyph on the red
        self._stop_button = stop
        self._text_btn = self._make_button(
            lambda s: self._set_mode("full"), self._s["text"], "chevron.down", size=12.0
        )
        with contextlib.suppress(Exception):
            from AppKit import NSImageRight

            self._text_btn.setImagePosition_(NSImageRight)
        self._chev_btn = self._make_button(
            lambda s: self._set_mode("capsule"), "", "chevron.up", size=11.0, h=26.0
        )
        self._close_btn = self._make_button(lambda s: self._dismiss(), "", "xmark", 11.0, h=26.0)
        for v in (
            self._dot,
            self._timer_label,
            self._phase_icon,
            self._title_label,
            self._sub_label,
            self._divider,
            self._text_btn,
            self._chev_btn,
            self._close_btn,
            stop,
        ):
            head.addSubview_(v)
        for i in range(2):
            for v in (self._m_label[i], self._m_track[i], self._m_fill[i]):
                head.addSubview_(v)
        content.addSubview_(head)
        content.addSubview_(self._progress_track)
        content.addSubview_(self._progress_fill)

        # Silence strip (amber), under the header.
        self._silence = plain()
        self._silence_label = _mk_label("", 12.0, 0.3)
        self._silence.addSubview_(self._silence_label)
        content.addSubview_(self._silence)

        # «↓ До кінця · N нових» — floats over the lower edge of the text.
        self._jump_btn = self._make_button(
            lambda s: self._jump_to_end(), "", None, size=12.0, h=26.0
        )
        content.addSubview_(self._jump_btn)

        # Footer.
        foot = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, W, _FOOT_H))
        foot.setWantsLayer_(True)
        foot.setAutoresizingMask_(NSViewWidthSizable | NSViewMaxYMargin)  # pinned bottom
        self._foot = foot
        self._foot_line = plain()
        self._copy_btn = self._make_button(
            lambda s: self._copy_all(self._copy_btn), self._s["copyAll"], "doc.on.doc", size=12.0
        )
        self._compact_btn = self._make_button(
            lambda s: self._toggle_compact(), "", "rectangle.compress.vertical", 11.0
        )
        self._sun = _mk_label("", 12.0, 0.0, secondary=True)
        self._sun.setAttributedStringValue_(_glyph_string("sun", NSColor.secondaryLabelColor, 12.0))
        self._sun.sizeToFit()
        self._slider = NSSlider.sliderWithValue_minValue_maxValue_target_action_(
            self._opacity, 0.3, 1.0, self._action_target, "act:"
        )
        self._slider.setTag_(self._reg(self._slider_changed))
        self._slider.setControlSize_(1)  # small
        self._ontop_btn = self._make_button(
            lambda s: self._toggle_on_top(), self._s["onTop"], "pin", size=12.0
        )
        self._open_btn = self._make_button(
            lambda s: self._open_text(), self._s["openText"], None, 12.5, 0.4,
            tint=(0.27, 0.74, 0.80, 1.0), h=30.0,
        )
        self._copy2_btn = self._make_button(
            lambda s: self._copy_all(self._copy2_btn), self._s["copy"], "doc.on.doc", 12.0, h=30.0
        )
        self._reveal_btn = self._make_button(
            lambda s: self._reveal_file(), self._s["reveal"], None, 12.0, h=30.0
        )
        for v in (
            self._foot_line,
            self._copy_btn,
            self._compact_btn,
            self._sun,
            self._slider,
            self._ontop_btn,
            self._open_btn,
            self._copy2_btn,
            self._reveal_btn,
        ):
            foot.addSubview_(v)
        content.addSubview_(foot)
        # Under Liquid Glass the content holder runs on Auto Layout, which turns every
        # fixed-mask subview into hard position/size constraints — those made the
        # window refuse to shrink to the capsule (it stuck at header + footer
        # height). Everything we place by hand in _relayout() is fully flexible.
        for parent in (head, foot):
            for v in list(parent.subviews()):
                v.setAutoresizingMask_(63)
        for v in (self._progress_track, self._progress_fill, self._silence, self._jump_btn, self._scroll):
            v.setAutoresizingMask_(63)
        self._apply_strings()

    # label + button text refresh -------------------------------------------------
    def _apply_strings(self) -> None:
        if self._head is None:
            return
        with contextlib.suppress(Exception):
            s = self._s
            self._m_label[0].setStringValue_(s["meterSys"])
            self._m_label[1].setStringValue_(s["meterMic"])
            for lb in self._m_label:
                lb.sizeToFit()
            for btn, key in (
                (self._text_btn, "text"),
                (self._copy_btn, "copyAll"),
                (self._ontop_btn, "onTop"),
                (self._open_btn, "openText"),
                (self._copy2_btn, "copy"),
                (self._reveal_btn, "reveal"),
            ):
                self._set_button_title(btn, s[key])
            self._chev_btn.setToolTip_(s["collapse"])
            self._close_btn.setToolTip_(s["close"])
            self._compact_btn.setToolTip_(s["compact"])
            self._slider.setToolTip_(s["opacity"])
            self._apply_progress()
            self._apply_done_text()
            self._update_jump()
            self._relayout()

    def _apply_progress(self) -> None:
        if self._head is None or self._phase != "draining":
            return
        with contextlib.suppress(Exception):
            done, total, unit = self._progress
            self._title_label.setStringValue_(self._s["draining"])
            if total > 0:
                key = "progressMin" if unit == "min" else "progressSeg"
                fmt = (lambda v: f"{v:.0f}") if unit != "min" else _fmt_minutes
                self._sub_label.setStringValue_(
                    self._s[key].format(done=fmt(done), total=fmt(total))
                )
            else:
                self._sub_label.setStringValue_(self._s["wrapping"])
            self._relayout()

    def _apply_done_text(self) -> None:
        if self._head is None or self._phase != "done":
            return
        with contextlib.suppress(Exception):
            self._title_label.setStringValue_(self._s["done"])
            parts = []
            dur = self._done.get("duration")
            if dur:
                parts.append(self._s["durMin"].format(n=_fmt_minutes(dur / 60.0)))
            v = self._done.get("voices")
            if v:
                parts.append(self._s["voices1"] if v == 1 else self._s["voices"].format(n=v))
            self._sub_label.setStringValue_(" · ".join(parts))
            has_path = bool(self._done.get("path"))
            for b in (self._open_btn, self._reveal_btn):
                b.setEnabled_(has_path)

    def _apply_ontop_button(self) -> None:
        if self._ontop_btn is None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSColor

            self._ontop_btn._tint = (0.27, 0.74, 0.80, 0.22) if self._on_top else None
            col = NSColor.systemTealColor() if self._on_top else NSColor.labelColor()
            self._set_button_title(self._ontop_btn, self._s["onTop"], col)
            self._ontop_btn._paint()

    # phase → what is visible ---------------------------------------------------
    def _apply_phase_visibility(self) -> None:
        if self._head is None:
            return
        live = self._phase == "live"
        draining = self._phase == "draining"
        done = self._phase == "done"
        cap = self._mode == "capsule"
        full = not cap
        for v in (self._dot, self._timer_label, *self._m_label, *self._m_track, *self._m_fill):
            v.setHidden_(not live)
        for v in (self._phase_icon, self._title_label, self._sub_label):
            v.setHidden_(live)
        self._stop_button.setHidden_(done)
        self._text_btn.setHidden_(not (live and cap))
        self._chev_btn.setHidden_(not (live and full))
        self._divider.setHidden_(not (live and full))
        self._close_btn.setHidden_(live)
        self._progress_track.setHidden_(not draining)
        self._progress_fill.setHidden_(not draining)
        self._scroll.setHidden_(cap)
        self._foot.setHidden_(cap)
        self._grip_view.setHidden_(cap)
        for v in (self._copy_btn, self._compact_btn, self._sun, self._slider, self._ontop_btn):
            v.setHidden_(done)
        for v in (self._open_btn, self._copy2_btn, self._reveal_btn):
            v.setHidden_(not done)
        if draining:
            self._set_icon("waveform", "teal")
            self._apply_progress()
        elif done:
            self._set_icon("checkmark.circle.fill", "green")
            self._apply_done_text()
        self._update_silence_strip(None)
        self._update_jump()
        self._apply_ontop_button()
        self._restyle()

    def _set_icon(self, symbol: str, colour: str) -> None:
        with contextlib.suppress(Exception):
            from AppKit import (
                NSColor,
                NSImage,
                NSImageSymbolConfiguration,
            )

            img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(symbol, None)
            cfg = NSImageSymbolConfiguration.configurationWithPointSize_weight_scale_(16.0, 5, 2)
            img = img.imageWithSymbolConfiguration_(cfg)
            self._phase_icon.setImage_(img)
            self._phase_icon.setContentTintColor_(
                NSColor.systemGreenColor() if colour == "green" else NSColor.systemTealColor()
            )

    # geometry ------------------------------------------------------------------
    def _relayout(self) -> None:
        """Place header/footer/scroll for the current size, mode and phase. Cheap and
        idempotent — runs on every frame change (also during the resize animation)."""
        if self._content is None or self._head is None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSMakeRect

            b = self._content.bounds()
            W, H = float(b.size.width), float(b.size.height)
            cap = self._mode == "capsule"
            live = self._phase == "live"
            done = self._phase == "done"
            self._head.setFrame_(NSMakeRect(0, H - _HEAD_H, W, _HEAD_H))
            cy = (_HEAD_H - 0) / 2.0  # vertical centre inside the header

            def put(view, x, w, h, y=None):
                view.setFrame_(NSMakeRect(x, (cy - h / 2.0) if y is None else y, w, h))

            # right edge: the corner arc must be cleared (radius 16, capsule 24)
            pad = 16.0 if not cap else 18.0
            sd = float(_STOP_D)
            if live:
                put(self._dot, 18.0, 8.0, 8.0)
                self._timer_label.sizeToFit()
                tw = max(float(self._timer_label.frame().size.width), 52.0)
                th = float(self._timer_label.frame().size.height)
                put(self._timer_label, 34.0, tw, th)
                mx = 34.0 + tw + 10.0
                lw = max(
                    math.ceil(float(lb.attributedStringValue().size().width)) for lb in self._m_label
                ) + 4.0
                track_w = 92.0
                for i, rowc in enumerate((cy + 8.5, cy - 8.5)):
                    lb = self._m_label[i]
                    lh = float(lb.frame().size.height)
                    put(lb, mx, lw, lh, y=rowc - lh / 2.0)
                    put(self._m_track[i], mx + lw + 6.0, track_w, 4.0, y=rowc - 2.0)
                    self._set_meter(i, self._shown_levels[i])
                if cap:
                    tbw = self._fit(self._text_btn, 28.0, 22.0)
                    put(self._text_btn, W - pad - tbw, tbw, 28.0)
                    put(self._stop_button, W - pad - tbw - 8.0 - sd, sd, sd)
                else:
                    cw = 26.0
                    put(self._chev_btn, W - pad - cw, cw, cw)
                    put(self._divider, W - pad - cw - 10.0, 1.0, 22.0)
                    put(self._stop_button, W - pad - cw - 20.0 - sd, sd, sd)
            else:
                put(self._phase_icon, 18.0, 22.0, 22.0)
                right = W - pad
                cw = 26.0
                put(self._close_btn, right - cw, cw, cw)
                right -= cw + 8.0
                if not done:
                    put(self._stop_button, right - sd, sd, sd)
                    right -= sd + 8.0
                tw = max(right - 52.0, 40.0)
                self._title_label.sizeToFit()
                self._sub_label.sizeToFit()
                put(self._title_label, 52.0, tw, float(self._title_label.frame().size.height), y=cy + 0.0)
                put(self._sub_label, 52.0, tw, float(self._sub_label.frame().size.height), y=cy - 17.0)
            # hairline under the header (full mode)
            self._progress_track.setFrame_(NSMakeRect(0, H - _HEAD_H - 2.0, W, 2.0))
            done_n, total, _u = self._progress
            frac = max(0.0, min(1.0, done_n / total)) if total > 0 else 0.0
            self._progress_fill.setFrame_(NSMakeRect(0, H - _HEAD_H - 2.0, W * frac, 2.0))
            if cap:
                return
            self._foot.setFrame_(NSMakeRect(0, 0, W, _FOOT_H))
            self._foot_line.setFrame_(NSMakeRect(0, _FOOT_H - 1.0, W, 1.0))
            fy = (_FOOT_H - 1.0) / 2.0
            if done:
                x = 16.0
                for btn in (self._open_btn, self._copy2_btn, self._reveal_btn):
                    bw = self._fit(btn, 30.0, 26.0)
                    btn.setFrame_(NSMakeRect(x, fy - 15.0, bw, 30.0))
                    x += bw + 8.0
            else:
                cbw = self._fit(self._copy_btn, 26.0, 22.0)
                self._copy_btn.setFrame_(NSMakeRect(12.0, fy - 13.0, cbw, 26.0))
                gx = W - 34.0  # leave the resize grip in the corner
                tbw = self._fit(self._ontop_btn, 26.0, 22.0)
                gx -= tbw
                self._ontop_btn.setFrame_(NSMakeRect(gx, fy - 13.0, tbw, 26.0))
                sw = 84.0
                gx -= 10.0 + sw
                self._slider.setFrame_(NSMakeRect(gx, fy - 8.0, sw, 16.0))
                self._sun.sizeToFit()
                sunw = float(self._sun.frame().size.width)
                gx -= 4.0 + sunw
                self._sun.setFrame_(
                    NSMakeRect(gx, fy - float(self._sun.frame().size.height) / 2.0, sunw,
                               float(self._sun.frame().size.height))
                )
                gx -= 8.0 + 26.0
                self._compact_btn.setFrame_(NSMakeRect(gx, fy - 13.0, 26.0, 26.0))
                # hide the middle widgets if the window is too narrow for them
                narrow = gx < 12.0 + cbw + 8.0
                for v in (self._compact_btn, self._sun, self._slider):
                    v.setHidden_(narrow)
            # silence strip + scroll
            strip_h = 24.0 if self._silence_on else 0.0
            top = H - _HEAD_H - (2.0 if self._phase == "draining" else 0.0)
            self._silence.setHidden_(not self._silence_on)
            if self._silence_on:
                self._silence.setFrame_(NSMakeRect(0, top - strip_h, W, strip_h))
                self._silence_label.sizeToFit()
                lw2 = float(self._silence_label.frame().size.width)
                lh2 = float(self._silence_label.frame().size.height)
                self._silence_label.setFrame_(
                    NSMakeRect((W - lw2) / 2.0, (strip_h - lh2) / 2.0, lw2, lh2)
                )
            self._scroll.setFrame_(NSMakeRect(0, _FOOT_H, W, max(top - strip_h - _FOOT_H, 0.0)))
            jw = self._fit(self._jump_btn, 26.0, 22.0)
            self._jump_btn.setFrame_(NSMakeRect((W - jw) / 2.0, _FOOT_H + 10.0, jw, 26.0))

    def _set_meter(self, i: int, level: float) -> None:
        with contextlib.suppress(Exception):
            from AppKit import NSMakeRect

            tr = self._m_track[i].frame()
            lv = max(0.0, min(1.0, level))
            self._m_fill[i].setFrame_(NSMakeRect(tr.origin.x, tr.origin.y, tr.size.width * lv, tr.size.height))

    def _resolved_cg(self, color_fn):
        """CGColor of ``color_fn()`` resolved under the panel's appearance. Takes a
        callable on purpose: colorWithAlphaComponent_ freezes a dynamic colour at
        CALL time, so the alpha variant has to be built inside the appearance block."""
        out = {}

        def make():
            out["c"] = color_fn().CGColor()

        ap = self._window.effectiveAppearance() if self._window is not None else None
        if ap is not None and hasattr(ap, "performAsCurrentDrawingAppearance_"):
            ap.performAsCurrentDrawingAppearance_(make)
        else:
            make()
        return out["c"]

    def _restyle(self) -> None:
        """Re-resolve every layer colour under the panel's appearance (CALayer
        freezes CGColors; a theme flip must repaint them)."""
        if self._head is None or self._window is None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSColor

            for tr in self._m_track:
                tr.layer().setBackgroundColor_(
                    self._resolved_cg(lambda: NSColor.labelColor().colorWithAlphaComponent_(0.16))
                )
            hair = self._resolved_cg(lambda: NSColor.labelColor().colorWithAlphaComponent_(0.10))
            for v in (self._divider, self._foot_line):
                v.layer().setBackgroundColor_(hair)
            self._progress_track.layer().setBackgroundColor_(
                self._resolved_cg(lambda: NSColor.labelColor().colorWithAlphaComponent_(0.12))
            )
            self._progress_fill.layer().setBackgroundColor_(
                NSColor.systemTealColor().CGColor()
            )
            self._dot.layer().setBackgroundColor_(NSColor.systemRedColor().CGColor())
            self._silence.layer().setBackgroundColor_(
                NSColor.systemOrangeColor().colorWithAlphaComponent_(0.20).CGColor()
            )
            self._silence_label.setTextColor_(NSColor.systemOrangeColor())
            for b in (
                self._stop_button, self._text_btn, self._chev_btn, self._close_btn,
                self._jump_btn, self._copy_btn, self._compact_btn, self._ontop_btn,
                self._open_btn, self._copy2_btn, self._reveal_btn,
            ):
                b._paint()

    # modes ---------------------------------------------------------------------
    def _full_rect_from_saved(self):
        from AppKit import NSMakeRect

        f = self._saved_frame
        if f:
            rect = NSMakeRect(
                f.get("x", 0), f.get("y", 0), f.get("w", _WIDTH), f.get("h", _HEIGHT)
            )
        else:
            rect = self._default_frame()
        return self._clamp_to_visible(rect)

    def _capsule_rect_for(self, full):
        from AppKit import NSMakeRect

        cx = full.origin.x + full.size.width / 2.0
        top = full.origin.y + full.size.height
        return self._clamp_to_visible(
            NSMakeRect(cx - _CAP_W / 2.0, top - _HEAD_H, _CAP_W, _HEAD_H), _CAP_W, _HEAD_H
        )

    def _set_limits(self, mode: str) -> None:
        from AppKit import NSMakeSize

        with contextlib.suppress(Exception):
            if mode == "capsule":
                self._window.setMinSize_(NSMakeSize(_CAP_W, _HEAD_H))
                self._window.setMaxSize_(NSMakeSize(_CAP_W, _HEAD_H))
            else:
                self._window.setMinSize_(NSMakeSize(_MIN_W, _COMPACT_MIN_H if self._compact else _MIN_H))
                self._window.setMaxSize_(NSMakeSize(1.0e7, 1.0e7))

    def _apply_radius(self, r: float) -> None:
        """One place that sets the corner radius on EVERY layer that paints a corner
        (glass, content mask, tint underlay) — a layer left at the old radius shows
        up as a square corner under the rounded one (автор: «прямокутні кути»)."""
        with contextlib.suppress(Exception):
            glass = self._glass
            if glass is not None and hasattr(glass, "setCornerRadius_"):
                glass.setCornerRadius_(r)
        scroll = None
        with contextlib.suppress(Exception):
            scroll = self._textview.enclosingScrollView()
        for v in (self._content, self._fill, self._glass, scroll):
            with contextlib.suppress(Exception):
                if v is None:
                    continue
                v.setWantsLayer_(True)
                lay = v.layer()
                if lay is not None:
                    lay.setCornerRadius_(r)
                    lay.setMasksToBounds_(True)  # жодної квадратної підкладки під заокругленням
                    with contextlib.suppress(Exception):
                        lay.setCornerCurve_("continuous")
        with contextlib.suppress(Exception):
            from AppKit import NSColor

            self._window.setOpaque_(False)
            self._window.setBackgroundColor_(NSColor.clearColor())
            self._window.invalidateShadow()

    def _set_mode(self, mode: str, animate: bool = True) -> None:
        """capsule ↔ full in the SAME window: top edge and centre stay put, the
        frame animates (~0.3 s, see animationResizeTime_)."""
        if self._window is None or mode == self._mode:
            return
        from AppKit import NSMakeRect

        cur = self._window.frame()
        if mode == "capsule":
            if not self._compact:
                self._full_frame = cur
            elif self._full_frame is None:
                self._full_frame = cur
            target = self._capsule_rect_for(self._full_frame if not self._compact else cur)
            # keep the on-screen centre of the current frame
            cx = cur.origin.x + cur.size.width / 2.0
            top = cur.origin.y + cur.size.height
            target = self._clamp_to_visible(
                NSMakeRect(cx - _CAP_W / 2.0, top - _HEAD_H, _CAP_W, _HEAD_H), _CAP_W, _HEAD_H
            )
        else:
            ff = self._full_frame
            w = ff.size.width if ff is not None else _WIDTH
            h = _COMPACT_H if self._compact else (ff.size.height if ff is not None else _HEIGHT)
            cx = cur.origin.x + cur.size.width / 2.0
            top = cur.origin.y + cur.size.height
            target = self._clamp_to_visible(
                NSMakeRect(cx - w / 2.0, top - h, w, h),
                _MIN_W,
                _COMPACT_MIN_H if self._compact else _MIN_H,
            )
        self._mode = mode
        self._animating = True
        try:
            self._set_limits(mode)
            if mode == "full":
                self._apply_radius(_RADIUS)
                self._apply_phase_visibility()
            else:
                self._apply_radius(_HEAD_H / 2.0)
            self._window.setFrame_display_animate_(target, True, animate)
        finally:
            self._animating = False
        if mode == "capsule":
            self._apply_phase_visibility()
        self._relayout()
        if mode == "full":
            self._jump_to_end()
        self._emit_current_frame()

    def _toggle_compact(self) -> None:
        if self._window is None or self._mode != "full":
            return
        from AppKit import NSMakeRect

        cur = self._window.frame()
        if not self._compact:
            self._full_frame = cur
            self._compact = True
            h = _COMPACT_H
        else:
            self._compact = False
            h = self._full_frame.size.height if self._full_frame is not None else _HEIGHT
        target = self._clamp_to_visible(
            NSMakeRect(cur.origin.x, cur.origin.y + cur.size.height - h, cur.size.width, h),
            _MIN_W, _COMPACT_MIN_H if self._compact else _MIN_H,
        )
        self._animating = True
        try:
            self._set_limits("full")
            self._window.setFrame_display_animate_(target, True, True)
        finally:
            self._animating = False
        self._relayout()
        self._jump_to_end()
        self._emit_current_frame()

    def _emit_current_frame(self) -> None:
        """Persist the FULL-size frame only: the capsule/compact shapes must not
        overwrite the remembered window (they report their position, not their size)."""
        if self._window is None or self._animating:
            return
        with contextlib.suppress(Exception):
            cur = self._window.frame()
            ff = self._full_frame
            if self._mode == "full" and not self._compact:
                self._full_frame = cur
                x, y, w, h = cur.origin.x, cur.origin.y, cur.size.width, cur.size.height
            elif ff is not None:
                w, h = ff.size.width, ff.size.height
                x = cur.origin.x + cur.size.width / 2.0 - w / 2.0
                y = cur.origin.y + cur.size.height - h
            else:
                return
            self._emit_frame({"x": x, "y": y, "w": w, "h": h})

    def _dismiss(self) -> None:
        self._stop_timer()
        if self._window is not None:
            with contextlib.suppress(Exception):
                self._window.orderOut_(None)

    # footer actions --------------------------------------------------------------
    def _all_text(self) -> str:
        with contextlib.suppress(Exception):
            return str(self._textview.string())
        return ""

    def _copy_all(self, btn) -> None:
        with contextlib.suppress(Exception):
            from AppKit import NSPasteboard, NSPasteboardTypeString

            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(self._all_text(), NSPasteboardTypeString)
        # Brief confirmation in the caption itself, then restore.
        with contextlib.suppress(Exception):
            key = "copyAll" if btn is self._copy_btn else "copy"
            self._set_button_title(btn, self._s["copied"])
            self._relayout()

            def back():
                self._set_button_title(btn, self._s[key])
                self._relayout()

            import libdispatch

            when = libdispatch.dispatch_time(libdispatch.DISPATCH_TIME_NOW, int(1.5e9))
            libdispatch.dispatch_after(when, libdispatch.dispatch_get_main_queue(), back)

    def _open_text(self) -> None:
        path = self._done.get("path")
        cb = getattr(self, "_on_open_text", None)
        if path and cb is not None:
            try:
                cb(str(path))
                self._dismiss()  # текст уже в Історії — плашка зайва (автор 05.12)
                return
            except Exception as e:
                print(f"⚠️ open_text callback failed: {e}")
        if path:
            with contextlib.suppress(Exception):
                from AppKit import NSWorkspace
                from Foundation import NSURL

                NSWorkspace.sharedWorkspace().openURL_(NSURL.fileURLWithPath_(str(path)))
            self._dismiss()

    def _reveal_file(self) -> None:
        path = self._done.get("path")
        if path:
            with contextlib.suppress(Exception):
                from AppKit import NSWorkspace
                from Foundation import NSURL

                NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(
                    [NSURL.fileURLWithPath_(str(path))]
                )

    def _toggle_on_top(self) -> None:
        self._on_top = not self._on_top
        self._apply_level()
        self._apply_ontop_button()
        if self._on_top_change is not None:
            with contextlib.suppress(Exception):
                self._on_top_change(self._on_top)

    def _slider_changed(self, sender) -> None:
        v = max(0.0, min(1.0, float(sender.doubleValue())))
        self._opacity = v
        self._apply_transp()
        if self._on_opacity_change is not None:
            with contextlib.suppress(Exception):
                self._on_opacity_change(v)

    # tick: timer, meters, silence ----------------------------------------------------
    def _start_timer(self) -> None:
        self._stop_timer()
        with contextlib.suppress(Exception):
            from Foundation import NSTimer

            self._timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
                0.1, True, lambda _t: self._tick()
            )
        self._tick()

    def _stop_timer(self) -> None:
        t = self._timer
        self._timer = None
        if t is not None:
            with contextlib.suppress(Exception):
                t.invalidate()

    def _tick(self) -> None:
        if self._window is None or self._phase != "live":
            return
        with contextlib.suppress(Exception):
            if not self._window.isVisible():
                return
            el = max(0, int(time.monotonic() - (self._t0 or time.monotonic())))
            txt = _fmt_clock(el)
            if txt != self._timer_label.stringValue():
                self._timer_label.setStringValue_(txt)
                self._relayout()
            sys_l, mic_l, silent = self._levels[0], self._levels[1], None
            if self._status_provider is not None:
                sys_l, mic_l, silent = self._status_provider()
            # a little smoothing: rise fast, fall slowly
            new = []
            for old, v in zip(self._shown_levels, (sys_l, mic_l), strict=False):
                new.append(max(v, old * 0.78))
            self._shown_levels = (new[0], new[1])
            for i in range(2):
                self._set_meter(i, self._shown_levels[i])
            self._update_silence_strip(silent)

    def _update_silence_strip(self, silent) -> None:
        on = bool(silent is not None and silent >= _SILENT_SHOW_SEC and self._phase == "live")
        if on:
            txt = self._s["silent"].format(n=int(silent))
            if txt != self._silence_label.stringValue():
                self._silence_label.setStringValue_(txt)
        if on != self._silence_on or on:
            self._silence_on = on
            if self._mode == "full":
                self._relayout()
        else:
            self._silence_on = on

    # follow / «N нових» ------------------------------------------------------------
    def _at_bottom(self) -> bool:
        try:
            doc = float(self._textview.frame().size.height)
            vis = self._scroll.contentView().documentVisibleRect()
            return float(vis.origin.y + vis.size.height) >= doc - 40.0
        except Exception:
            return True

    def _update_jump(self) -> None:
        if self._jump_btn is None:
            return
        with contextlib.suppress(Exception):
            show = self._unread > 0 and self._mode == "full"
            self._jump_btn.setHidden_(not show)
            if show:
                self._jump_btn._tint = (0.27, 0.74, 0.80, 1.0)
                self._set_button_title(self._jump_btn, self._s["jump"].format(n=self._unread))
                self._jump_btn._paint()
                self._relayout()

    def _jump_to_end(self) -> None:
        with contextlib.suppress(Exception):
            from Foundation import NSMakeRange

            self._textview.scrollRangeToVisible_(NSMakeRange(self._textview.textStorage().length(), 0))
        self._unread = 0
        self._update_jump()

    def _on_scrolled(self) -> None:
        if self._unread and self._at_bottom():
            self._unread = 0
            self._update_jump()

    # «важливе» -----------------------------------------------------------------------
    def _on_link(self, link: str) -> bool:
        if not link.startswith("pysar-star:"):
            return False
        with contextlib.suppress(Exception):
            idx = int(link.split(":", 1)[1])
            self._toggle_star(idx)
        return True

    def _toggle_star(self, idx: int) -> None:
        if not (0 <= idx < len(self._blocks)):
            return
        from AppKit import (
            NSBackgroundColorAttributeName,
            NSColor,
            NSFont,
            NSFontAttributeName,
            NSForegroundColorAttributeName,
            NSLinkAttributeName,
        )
        from Foundation import NSAttributedString, NSMakeRange

        blk = self._blocks[idx]
        blk["important"] = not blk["important"]
        storage = self._textview.textStorage()
        star_rng = NSMakeRange(blk["star_loc"], 1)
        attrs = {
            NSFontAttributeName: NSFont.systemFontOfSize_(13.0),
            NSForegroundColorAttributeName: NSColor.systemOrangeColor()
            if blk["important"]
            else NSColor.tertiaryLabelColor(),
            NSLinkAttributeName: blk["link"],
        }
        storage.replaceCharactersInRange_withAttributedString_(
            star_rng, _glyph_string(
                "star_on" if blk["important"] else "star",
                NSColor.systemOrangeColor if blk["important"] else NSColor.tertiaryLabelColor,
                13.0,
                {NSLinkAttributeName: blk["link"]},
            )
        )
        body = NSMakeRange(blk["body_loc"], blk["body_len"])
        if blk["important"]:
            storage.addAttribute_value_range_(
                NSBackgroundColorAttributeName,
                NSColor.systemOrangeColor().colorWithAlphaComponent_(0.14),
                body,
            )
        else:
            storage.removeAttribute_range_(NSBackgroundColorAttributeName, body)
        if self._on_marks_change is not None:
            with contextlib.suppress(Exception):
                self._on_marks_change(self.marks())

    def marks(self) -> list[dict]:
        """The «important» lines so far: [{"clock", "source", "label", "text"}]."""
        return [
            {"clock": b["clock"], "source": b["source"], "label": b["label"], "text": b["text"]}
            for b in self._blocks
            if b["important"]
        ]

    # ── build the floating-island panel ─────────────────────────────────────────
    def _build(self) -> None:
        from AppKit import (
            NSBackingStoreBuffered,
            NSBezierPath,
            NSColor,
            NSEdgeInsetsMake,
            NSFont,
            NSImage,
            NSMakeRect,
            NSMakeSize,
            NSScrollView,
            NSTextView,
            NSViewHeightSizable,
            NSViewMaxYMargin,
            NSViewMinXMargin,
            NSViewMinYMargin,
            NSViewWidthSizable,
            NSVisualEffectBlendingModeBehindWindow,
            NSVisualEffectMaterialPopover,
            NSVisualEffectStateActive,
            NSVisualEffectView,
            NSWindowStyleMaskBorderless,
            NSWindowStyleMaskNonactivatingPanel,
            NSWindowStyleMaskResizable,
        )

        frame = NSMakeRect(0, 0, _WIDTH, _HEIGHT)

        # ── panel (borderless, non-activating, resizable) ──
        style = (
            NSWindowStyleMaskBorderless
            | NSWindowStyleMaskResizable
            | NSWindowStyleMaskNonactivatingPanel
        )
        # _IslandPanel, not a bare NSPanel: a borderless window answers NO to
        # canBecomeKeyWindow, which silently made the transcript unselectable
        # (see the class comment below).
        win = _IslandPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            frame, style, NSBackingStoreBuffered, False
        )
        win.setTitle_(self._title)
        win.setOpaque_(False)
        win.setBackgroundColor_(NSColor.clearColor())
        win.setHasShadow_(True)
        win.setMovableByWindowBackground_(True)  # padding/empty areas drag too
        win.setReleasedWhenClosed_(False)  # reused across opens
        win.setMinSize_(NSMakeSize(_MIN_W, _MIN_H))
        with contextlib.suppress(Exception):
            win.setBecomesKeyOnlyIfNeeded_(True)
            win.setFloatingPanel_(True)
            win.setHidesOnDeactivate_(False)

        from AppKit import NSView

        # ── island backing: REAL Liquid Glass (NSGlassEffectView, macOS 26 Tahoe) ──
        # The desktop refracts through it like a lens and the text laid on top stays
        # perfectly crisp — the transparency slider thins a separate tint underlay
        # (self._fill) rather than the whole window, so lowering it no longer fades
        # the text. Pre-Tahoe falls back to the masked NSVisualEffectView blur.
        # 05.12.2026: автор — «скло несправжне», коли NSGlassEffectView + майже
        # непрозора підкладка (0.92) читались як розмита картинка; і ж — «над реальним
        # LiquidGlass не попрацювали». Тепер: справжнє скло + тонка тінт-підкладка
        # (макс. 0.42, повзунок її витончує); без NSGlassEffectView — NSVisualEffectView.
        glass_cls = _glass_effect_class()

        if glass_cls is not None:
            glass = glass_cls.alloc().initWithFrame_(frame)
            with contextlib.suppress(Exception):
                glass.setStyle_(0)  # Regular: frosted glass with a gentle blur
            with contextlib.suppress(Exception):
                # contentLensing OFF: continuous refraction of the moving desktop is
                # the big GPU cost (WindowServer balloons on 8 GB); blur+translucency
                # stay, only the edge shimmer goes.
                glass.set_contentLensing_(False)
            with contextlib.suppress(Exception):
                glass.setCornerRadius_(_RADIUS)
            with contextlib.suppress(Exception):
                if glass.respondsToSelector_("setCornerCurve:"):
                    glass.setCornerCurve_("continuous")
            glass.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
            content = NSView.alloc().initWithFrame_(frame)
            content.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
            content.setWantsLayer_(True)
            with contextlib.suppress(Exception):
                content.layer().setCornerRadius_(_RADIUS)
                content.layer().setMasksToBounds_(True)
                # circular (default) reads sharper/rounder than macOS's own panels,
                # which all use the "squircle" continuous curve (same as SF Symbols /
                # app icons) — without this the island looks subtly "off-brand".
                content.layer().setCornerCurve_("continuous")
            glass.setContentView_(content)
            win.setContentView_(glass)
            self._glass = glass
        else:
            fx = NSVisualEffectView.alloc().initWithFrame_(frame)
            fx.setMaterial_(NSVisualEffectMaterialPopover)
            fx.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
            fx.setState_(NSVisualEffectStateActive)
            fx.setWantsLayer_(True)
            with contextlib.suppress(Exception):
                fx.layer().setCornerRadius_(_RADIUS)
                fx.layer().setMasksToBounds_(True)
                fx.layer().setCornerCurve_("continuous")
                fx.layer().setBorderWidth_(1.0)
                fx.layer().setBorderColor_(
                    NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14).CGColor()
                )
            fx.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)

            # Заокруглення — шаром (_apply_radius), а не картинкою-маскою: маска мала
            # фіксований радіус і ламала капсулу (24) проти повного вікна (16).
            win.setContentView_(fx)
            content = fx
            self._glass = fx

        # ── tint underlay (the slider thins THIS, never the text) ──
        with contextlib.suppress(Exception):
            fill = NSView.alloc().initWithFrame_(content.bounds())
            fill.setWantsLayer_(True)
            fill.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
            with contextlib.suppress(Exception):
                fill.layer().setCornerRadius_(_RADIUS)
                fill.layer().setMasksToBounds_(True)
                fill.layer().setCornerCurve_("continuous")
            content.addSubview_positioned_relativeTo_(fill, -1, None)  # below all content
            self._fill = fill

        # ── scroll view + text view (transparent so the blur shows through) ──
        scroll = NSScrollView.alloc().initWithFrame_(content.bounds())
        scroll.setHasVerticalScroller_(True)
        scroll.setAutohidesScrollers_(True)
        scroll.setBorderType_(0)  # NSNoBorder
        scroll.setDrawsBackground_(False)
        with contextlib.suppress(Exception):
            scroll.contentView().setDrawsBackground_(False)  # clip view must be clear too
        scroll.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        with contextlib.suppress(Exception):
            # Keep the overlay scroller clear of the corner resize-grip decoration
            # (bottom-right) — without this the scroller track paints right through it.
            scroll.setAutomaticallyAdjustsContentInsets_(False)
            scroll.setContentInsets_(NSEdgeInsetsMake(0.0, 0.0, 8.0, 0.0))

        tv = NSTextView.alloc().initWithFrame_(NSMakeRect(0, 0, _WIDTH, _HEIGHT))
        tv.setEditable_(False)
        tv.setSelectable_(True)  # let the user copy from the transcript
        tv.setRichText_(True)  # support attributed speaker labels
        tv.setDrawsBackground_(False)
        tv.setBackgroundColor_(NSColor.clearColor())
        tv.setAutoresizingMask_(NSViewWidthSizable)
        # ── live text reflow during window resize ──
        tv.setHorizontallyResizable_(False)
        tv.setVerticallyResizable_(True)
        tv.setMinSize_(NSMakeSize(0.0, 0.0))
        tv.setMaxSize_(NSMakeSize(1.0e7, 1.0e7))
        with contextlib.suppress(Exception):
            tc = tv.textContainer()
            tc.setWidthTracksTextView_(True)
            tc.setContainerSize_(NSMakeSize(tv.bounds().size.width, 1.0e7))
        with contextlib.suppress(Exception):
            tv.setFont_(NSFont.systemFontOfSize_(14.0))
            tv.setTextColor_(NSColor.labelColor())
            # the scroll view sits below the header row, so only a small top inset
            tv.setTextContainerInset_(NSMakeSize(20.0, 10.0))
        scroll.setDocumentView_(tv)
        content.addSubview_(scroll)
        self._textview = tv
        self._scroll = scroll
        with contextlib.suppress(Exception):
            from AppKit import NSCursor, NSCursorAttributeName

            tv.setLinkTextAttributes_({NSCursorAttributeName: NSCursor.pointingHandCursor()})

        # ── header (drag strip + timer/meters/stop/collapse), footer, strips ──
        # Added after the scroll view so they sit on top and get the clicks.
        self._build_chrome(content)
        tv.setDelegate_(self._action_target)  # «important» star clicks
        with contextlib.suppress(Exception):
            clip = scroll.contentView()
            clip.setPostsBoundsChangedNotifications_(True)
            from Foundation import NSNotificationCenter

            self._clip_obs = NSNotificationCenter.defaultCenter().addObserverForName_object_queue_usingBlock_(
                "NSViewBoundsDidChangeNotification", clip, None, lambda _n: self._on_scrolled()
            )

        # ── corner resize affordance (subtle native grow-box hint) ──
        # Inset well inside the 16px corner radius so masksToBounds doesn't clip the
        # lines along the curve (the previous grip sat ON the arc → looked broken).
        # Three thin, low-opacity diagonal lines decreasing toward the corner.
        with contextlib.suppress(Exception):
            from Quartz import (
                CAShapeLayer,
                CGPathAddLineToPoint,
                CGPathCreateMutable,
                CGPathMoveToPoint,
            )

            grip = NSView.alloc().initWithFrame_(
                NSMakeRect(content.bounds().size.width - 23, 7, 12, 12)
            )
            grip.setAutoresizingMask_(NSViewMinXMargin | NSViewMaxYMargin)
            grip.setWantsLayer_(True)
            self._grip_lines = []
            for sx, sy, ex, ey in ((1.5, 8.5, 10.5, 8.5), (5, 4.5, 10.5, 4.5)):  # 2 короткі риски, не діагоналі
                path = CGPathCreateMutable()
                CGPathMoveToPoint(path, None, sx, sy)
                CGPathAddLineToPoint(path, None, ex, ey)
                line = CAShapeLayer.alloc().init()
                line.setFillColor_(NSColor.clearColor().CGColor())
                line.setLineWidth_(0.9)
                line.setLineCap_("round")
                line.setPath_(path)
                grip.layer().addSublayer_(line)
                self._grip_lines.append(line)
            content.addSubview_(grip)
            self._grip_view = grip
            # stroke colour is theme-dependent (a frozen white was invisible on the
            # light theme) — painted by _apply_grip_color / _apply_theme_now below

        # paint the tint underlay at the current slider value
        self._apply_transp()

        # ── delegate (move + resize → frame persistence) ──
        self._delegate = _Delegate.alloc().init()
        self._delegate._owner = self
        win.setDelegate_(self._delegate)
        self._window = win
        self._content = content
        self._install_wake_observer()
        self._install_appearance_observer()
        self._apply_radius(_RADIUS)  # усі шари — одним радіусом і маскою (без квадратної підкладки)
        with contextlib.suppress(Exception):
            win.invalidateShadow()  # match the shadow to the masked rounded shape from the start
        self._apply_theme_now()  # start on the stored theme, not whatever AppKit inherits by default
        self._apply_phase_visibility()
        self._relayout()


# ── Island panel class (lazy, same pattern as the drag strip / delegate) ───────
def _make_island_class():
    import objc
    from AppKit import NSPanel

    class _IslandPanelImpl(NSPanel):
        # A BORDERLESS window answers NO to canBecomeKeyWindow — AppKit grants key
        # status only to windows with a title/resize bar. That single default made
        # the whole island read-only-to-the-eye: no key window → the NSTextView
        # never becomes first responder → a mouse drag never starts a selection and
        # ⌘C is delivered to whatever app is frontmost. `setSelectable_(True)` in
        # _build was therefore dead code — permission granted, access denied.
        #
        # Overriding it here (rather than switching to a titled window) keeps the
        # island's whole look. Focus stays polite because of the two flags already
        # set in _build: NSWindowStyleMaskNonactivatingPanel means taking key never
        # activates the app (no Dock switch, no menu-bar flip), and
        # becomesKeyOnlyIfNeeded=YES means the panel only takes key when the click
        # lands on a view that says it needs it — the text view (its
        # needsPanelToBecomeKey is YES) — while clicks on the drag strip, the
        # padding or the grip move/resize the island without stealing focus at all.
        def canBecomeKeyWindow(self):
            return True

        def animationResizeTime_(self, new_frame):
            # capsule ↔ expanded: a calm ~0.3 s, not AppKit's size-proportional default
            return 0.3

        def canBecomeMainWindow(self):
            # Key (to select/copy) but never main: this is an accessory island, and
            # main-window status is what makes AppKit treat it as the app's document
            # window (menu-bar ownership, window-menu entry).
            return False

        def performKeyEquivalent_(self, event):
            """Serve ⌘C / ⌘A ourselves instead of relying on the menu bar.

            Pysar runs as a menu-bar agent, and its Edit menu (with the standard
            copy:/selectAll: key equivalents) is installed only while the Settings
            window is open — see settings_window._install_main_menu. With just the
            island on screen there is no Edit menu, so a key window alone would give
            mouse selection but STILL no ⌘C. Routing the action through the responder
            chain (target=None) is exactly what a menu item does, so the text view
            handles it with its native implementation — including the case where the
            user never clicked into the text and nothing is selected (the action
            simply finds no responder and we fall through)."""
            handled = False
            with contextlib.suppress(Exception):
                from AppKit import NSApp, NSEventModifierFlagCommand

                mods = event.modifierFlags()
                if mods & NSEventModifierFlagCommand:
                    key = (event.charactersIgnoringModifiers() or "").lower()
                    sel = {"c": "copy:", "a": "selectAll:"}.get(key)
                    if sel is not None:
                        handled = bool(NSApp().sendAction_to_from_(sel, None, self))
            if handled:
                return True
            return objc.super(_IslandPanelImpl, self).performKeyEquivalent_(event)

    return _IslandPanelImpl


class _IslandPanelMeta:
    _cls = None

    def alloc(self):
        if _IslandPanelMeta._cls is None:
            _IslandPanelMeta._cls = _make_island_class()
        return _IslandPanelMeta._cls.alloc()


_IslandPanel = _IslandPanelMeta()


# ── Drag-strip view class (lazy, same pattern as the delegate) ─────────────────
def _make_dragstrip_class():
    from AppKit import NSView

    class _DragStripImpl(NSView):
        # NOTE: the selector is ``mouseDownCanMoveWindow`` (no trailing underscore —
        # it's a zero-arg property getter). A trailing underscore would register the
        # wrong selector ``mouseDownCanMoveWindow:`` that AppKit never calls.
        def mouseDownCanMoveWindow(self):
            return True

        def mouseDown_(self, event):
            with contextlib.suppress(Exception):
                window = self.window()
                if window is not None and hasattr(window, "performWindowDragWithEvent_"):
                    window.performWindowDragWithEvent_(event)

    return _DragStripImpl


class _DragStripMeta:
    _cls = None

    def alloc(self):
        if _DragStripMeta._cls is None:
            _DragStripMeta._cls = _make_dragstrip_class()
        return _DragStripMeta._cls.alloc()


_DragStrip = _DragStripMeta()


# ── Stop button view class (lazy, same pattern as the drag strip) ─────────────
# A plain borderless NSButton on glass reads as a flat grey slab: no edge, no
# reaction to the cursor, square-ish corners at 20px with a 10px radius. This
# subclass paints a proper capsule — a hairline refraction edge and a fill that
# answers hover and press — and repaints itself when the system flips theme,
# which a CGColor baked once at build time cannot do.
def _make_stop_button_class():
    import objc
    from AppKit import (
        NSButton,
        NSColor,
        NSTrackingActiveAlways,
        NSTrackingArea,
        NSTrackingInVisibleRect,
        NSTrackingMouseEnteredAndExited,
    )

    class _StopButtonImpl(NSButton):
        def _paint(self):
            """Repaint the capsule for the current appearance + mouse state."""
            with contextlib.suppress(Exception):
                layer = self.layer()
                if layer is None:
                    return
                dark = "Dark" in str(self.effectiveAppearance().name())
                # Milk on dark glass, ink on light glass — a single neutral, never
                # an accent colour: the island sits over someone else's window and
                # a coloured chip would fight whatever is underneath.
                base = 1.0 if dark else 0.0
                alpha = 0.10 if dark else 0.055
                if not self.isEnabled():
                    alpha *= 0.55  # draining: present, but clearly not clickable
                elif getattr(self, "_pressed", False):
                    alpha += 0.11
                elif getattr(self, "_hover", False):
                    alpha += 0.06
                tint = getattr(self, "_tint", None)
                if tint is not None:
                    # An accent chip (red stop, teal primary): solid fill, no edge.
                    r, g, b, a = tint
                    if not self.isEnabled():
                        a *= 0.45
                    elif getattr(self, "_pressed", False):
                        r, g, b = r * 0.82, g * 0.82, b * 0.82
                    elif getattr(self, "_hover", False):
                        r, g, b = min(1.0, r * 1.08 + 0.04), min(1.0, g * 1.08 + 0.04), min(1.0, b * 1.08 + 0.04)
                    layer.setBackgroundColor_(NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, a).CGColor())
                    layer.setBorderWidth_(0.0)
                    layer.setCornerRadius_(self.bounds().size.height / 2.0)
                    with contextlib.suppress(Exception):
                        layer.setCornerCurve_("continuous")
                    return
                layer.setBackgroundColor_(
                    NSColor.colorWithCalibratedWhite_alpha_(base, alpha).CGColor()
                )
                layer.setBorderWidth_(1.0)
                layer.setBorderColor_(
                    NSColor.colorWithCalibratedWhite_alpha_(
                        1.0 if dark else 0.0, 0.16 if dark else 0.09
                    ).CGColor()
                )
                # Radius follows the height, so it stays a capsule if the size changes.
                layer.setCornerRadius_(self.bounds().size.height / 2.0)
                with contextlib.suppress(Exception):
                    layer.setCornerCurve_("continuous")

        def viewDidChangeEffectiveAppearance(self):
            self._paint()

        def updateTrackingAreas(self):
            objc.super(_StopButtonImpl, self).updateTrackingAreas()
            with contextlib.suppress(Exception):
                for area in list(self.trackingAreas()):
                    self.removeTrackingArea_(area)
                # ActiveAlways, not ActiveInKeyWindow: the island is a
                # non-activating panel and never becomes key, so the key-window
                # variant would never fire.
                opts = (
                    NSTrackingMouseEnteredAndExited
                    | NSTrackingActiveAlways
                    | NSTrackingInVisibleRect
                )
                self.addTrackingArea_(
                    NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
                        self.bounds(), opts, self, None
                    )
                )

        def mouseEntered_(self, _event):
            self._hover = True
            self._paint()

        def mouseExited_(self, _event):
            self._hover = False
            self._pressed = False
            self._paint()

        def acceptsFirstMouse_(self, _event):
            # Non-activating panel, app never active: without this the first click
            # only "activates" and the button never fires (Stop "not clickable").
            return True

        def mouseDownCanMoveWindow(self):
            return False

        def mouseDown_(self, event):
            self._pressed = True
            self._paint()
            # super's mouseDown_ runs the whole tracking loop and fires the action
            # on mouse-up, so the release repaint below lands after the click.
            objc.super(_StopButtonImpl, self).mouseDown_(event)
            self._pressed = False
            self._paint()

    return _StopButtonImpl


class _StopButtonMeta:
    _cls = None

    def alloc(self):
        if _StopButtonMeta._cls is None:
            _StopButtonMeta._cls = _make_stop_button_class()
        return _StopButtonMeta._cls.alloc()


_StopButton = _StopButtonMeta()


# ── Stop-button target (lazy, same pattern as the drag strip) ─────────────────
def _make_stop_target_class():
    from AppKit import NSObject

    class _StopTargetImpl(NSObject):
        def stopClicked_(self, _sender):
            owner = getattr(self, "_owner", None)
            if owner is None or owner._on_stop is None or owner._stopping or owner._phase != "live":
                return
            # Paint the draining state before the callback: stopping drains the
            # transcription queue and can take a while, and the click must be
            # acknowledged in the same frame it happened. Set + repaint directly
            # rather than via set_stopping(), which defers to the main queue —
            # a button action already runs there, so deferring would only push
            # the acknowledgement into the next loop turn.
            owner._stopping = True
            owner._apply_stop_state()
            with contextlib.suppress(Exception):
                owner._on_stop()

    return _StopTargetImpl


class _StopTargetMeta:
    _cls = None

    def alloc(self):
        if _StopTargetMeta._cls is None:
            _StopTargetMeta._cls = _make_stop_target_class()
        return _StopTargetMeta._cls.alloc()


_StopTarget = _StopTargetMeta()


# ── NSWindowDelegate (frame-persistence only) ──────────────────────────────────
def _make_delegate_class():
    from AppKit import NSObject

    class _DelegateImpl(NSObject):
        def windowDidMove_(self, notification):
            with contextlib.suppress(Exception):
                owner = getattr(self, "_owner", None)
                if owner is not None:
                    owner._emit_current_frame()

        def windowDidResize_(self, notification):
            with contextlib.suppress(Exception):
                owner = getattr(self, "_owner", None)
                if owner is not None:
                    owner._relayout()
            self.windowDidMove_(notification)  # same payload: report the new frame
            with contextlib.suppress(Exception):
                # A borderless, non-opaque window derives its drop shadow from the
                # rendered layer shape, but AppKit doesn't always recompute that
                # automatically mid-drag — without this the shadow can lag behind
                # into a stale (rectangular-looking) shape while resizing.
                notification.object().invalidateShadow()

    return _DelegateImpl


class _DelegateMeta:
    _cls = None

    def alloc(self):
        if _DelegateMeta._cls is None:
            _DelegateMeta._cls = _make_delegate_class()
        return _DelegateMeta._cls.alloc()


_Delegate = _DelegateMeta()


# ── Shared action target + text-view delegate (lazy, same pattern) ─────────────
def _make_action_target_class():
    from AppKit import NSObject

    class _ActionTargetImpl(NSObject):
        def act_(self, sender):
            fn = getattr(self, "_handlers", {}).get(int(sender.tag()))
            if fn is not None:
                with contextlib.suppress(Exception):
                    fn(sender)

        # NSTextViewDelegate: a click on the «☆» link toggles «important».
        def textView_clickedOnLink_atIndex_(self, _tv, link, _idx):
            owner = getattr(self, "_owner", None)
            if owner is None:
                return False
            return bool(owner._on_link(str(link.absoluteString() if hasattr(link, "absoluteString") else link)))

    return _ActionTargetImpl


class _ActionTargetMeta:
    _cls = None

    def alloc(self):
        if _ActionTargetMeta._cls is None:
            _ActionTargetMeta._cls = _make_action_target_class()
        return _ActionTargetMeta._cls.alloc()


_ActionTarget = _ActionTargetMeta()
