"""Menu-bar popover (NSPopover + WKWebView) instead of the rumps menu.

Click on the status item shows tray_popover.html (340 px wide, height follows
the content, like the Osavul tray). The page never owns state: Python pushes a
snapshot with ``window.pysarState(<json>)`` and the page answers with JSON
actions through the ``pysarTray`` message handler. Actions are routed to the
SAME handlers the old menu items call (see Tray._popover_handlers), so no logic
is duplicated.

Safety net (04.12.2026): enabled() is False when config.TRAY_POPOVER is off,
env PYSAR_TRAY_POPOVER=0, or the html is missing; install() returns False on any
failure *before* it touches the status item — the rumps menu stays as it was.

Pure helpers (enabled, html_path, route, js_call) need no AppKit, so tests can
import this module anywhere; AppKit/WebKit are imported lazily in install().
"""

import base64
import contextlib
import json
import os
from collections.abc import Callable
from pathlib import Path

HTML_NAME = "tray_popover.html"
WIDTH = 340
MIN_H = 120
DEFAULT_H = 330
MAX_H = 700


def html_path() -> Path | None:
    """The page lives next to this module: the repo and the installed app both
    run the code from the same tree (Pysar.app's launcher points at the repo)."""
    p = Path(__file__).resolve().with_name(HTML_NAME)
    return p if p.is_file() else None


def flags_json(flags_dir: Path | None = None) -> str:
    """{code: data-URI} of the colour flags. WKWebView loads the page from a string
    (no file base URL), so the flags travel inside the page, once, at install."""
    d = flags_dir or Path(__file__).resolve().with_name("flags")
    out = {}
    if d.is_dir():
        for f in sorted(d.glob("*.png")):
            out[f.stem] = "data:image/png;base64," + base64.b64encode(f.read_bytes()).decode()
    return json.dumps(out)


def html_text(flags_dir: Path | None = None) -> str | None:
    """The page with the flag table filled in (None if the html is missing)."""
    path = html_path()
    if path is None:
        return None
    return path.read_text(encoding="utf-8").replace('"__FLAGS__"', flags_json(flags_dir), 1)


def enabled() -> bool:
    from ..config import TRAY_POPOVER

    if os.environ.get("PYSAR_TRAY_POPOVER", "").strip().lower() in ("0", "false", "no", "off"):
        return False
    return bool(TRAY_POPOVER) and html_path() is not None


def js_call(state: dict) -> str:
    """JS expression delivering a state snapshot. ensure_ascii keeps U+2028 and
    friends out of the script text; '<' is escaped too."""
    return "window.pysarState&&window.pysarState(%s)" % json.dumps(state).replace("<", "\\u003c")


def route(raw, handlers: dict[str, Callable]) -> bool:
    """Decode one page message and call its handler (valueless actions get no
    args). Unknown/garbled messages are ignored — a stale page can't crash AppKit."""
    try:
        msg = json.loads(raw) if isinstance(raw, (str, bytes)) else dict(raw)
        handler = handlers.get(msg.get("action"))
        if handler is None:
            return False
        if "value" in msg:
            handler(msg["value"])
        else:
            handler()
        return True
    except Exception as e:
        print(f"⚠️ tray popover bridge: {e}")
        return False


class TrayPopover:
    """Owns the popover. All methods must run on the main thread."""

    def __init__(self, handlers: dict[str, Callable], state_provider: Callable[[], dict]):
        self._handlers = handlers
        self._state_provider = state_provider
        self._popover = None
        self._view = None
        self._item = None
        self._bridge = None

    # ── wiring ────────────────────────────────────────────────────────────────
    def install(self, status_item) -> bool:
        """Build the popover and swap the status item's menu for a click action.
        Everything fallible happens first; the status item is touched last."""
        try:
            import objc  # noqa: F401
            from AppKit import NSMakeRect, NSPopover, NSViewController
            from WebKit import WKWebView, WKWebViewConfiguration

            html = html_text()
            if html is None:
                return False
            self._bridge = _make_bridge_class().alloc().initWithOwner_(self)
            cfg = WKWebViewConfiguration.alloc().init()
            cfg.userContentController().addScriptMessageHandler_name_(self._bridge, "pysarTray")
            view = WKWebView.alloc().initWithFrame_configuration_(
                NSMakeRect(0, 0, WIDTH, DEFAULT_H), cfg
            )
            with contextlib.suppress(Exception):
                view.setValue_forKey_(False, "drawsBackground")
            view.loadHTMLString_baseURL_(html, None)
            vc = NSViewController.alloc().init()
            vc.setView_(view)
            pop = NSPopover.alloc().init()
            pop.setContentSize_((WIDTH, DEFAULT_H))
            pop.setBehavior_(1)  # transient: a click elsewhere closes it
            pop.setContentViewController_(vc)
            button = status_item.button()
            if button is None:
                return False
        except Exception as e:
            print(f"⚠️ tray popover unavailable, classic menu kept: {e}")
            return False
        self._view, self._popover, self._item = view, pop, status_item
        status_item.setMenu_(None)
        button.setTarget_(self._bridge)
        button.setAction_("togglePopover:")
        return True

    # ── runtime ───────────────────────────────────────────────────────────────
    def toggle(self) -> None:
        pop = self._popover
        if pop is None:
            return
        if pop.isShown():
            pop.performClose_(None)
            return
        self.push()
        with contextlib.suppress(Exception):
            self._view.evaluateJavaScript_completionHandler_(
                "window.pysarShown&&window.pysarShown()", None
            )
        btn = self._item.button()
        pop.showRelativeToRect_ofView_preferredEdge_(btn.bounds(), btn, 1)  # 1 = below the bar
        with contextlib.suppress(Exception):
            from AppKit import NSApp

            NSApp().activateIgnoringOtherApps_(True)

    def is_shown(self) -> bool:
        return bool(self._popover is not None and self._popover.isShown())

    def close(self) -> None:
        if self.is_shown():
            self._popover.performClose_(None)

    def push(self) -> None:
        """Send the current snapshot to the page (a no-op until the page is up;
        it announces itself with 'ready' and gets a push then)."""
        if self._view is None:
            return
        with contextlib.suppress(Exception):
            state = self._state_provider()
            self._apply_theme(state.get("theme"))
            self._view.evaluateJavaScript_completionHandler_(js_call(state), None)

    def _apply_theme(self, theme) -> None:
        """Make the popover's own material match a forced light/dark UI theme
        (auto follows the system), so the page never sits on a mismatched backdrop."""
        with contextlib.suppress(Exception):
            from AppKit import NSAppearance

            name = {"light": "NSAppearanceNameAqua", "dark": "NSAppearanceNameDarkAqua"}.get(theme)
            self._popover.setAppearance_(NSAppearance.appearanceNamed_(name) if name else None)

    def fit(self, height) -> None:
        pop = self._popover
        if pop is None:
            return
        with contextlib.suppress(Exception):
            cap = MAX_H
            with contextlib.suppress(Exception):
                from AppKit import NSScreen

                cap = min(MAX_H, int(NSScreen.mainScreen().visibleFrame().size.height) - 40)
            h = int(float(height))
            pop.setContentSize_((WIDTH, max(MIN_H, min(h, cap))))


_BRIDGE_CLS = None


def _make_bridge_class():
    global _BRIDGE_CLS
    if _BRIDGE_CLS is None:
        _BRIDGE_CLS = _define_bridge_class()
    return _BRIDGE_CLS


def _define_bridge_class():
    """Obj-C glue, defined lazily so importing the module needs no AppKit:
    WKScriptMessageHandler (page → Python) and the status button's target."""
    from AppKit import NSObject

    class _TrayBridge(NSObject):
        def initWithOwner_(self, owner):
            import objc

            self = objc.super(_TrayBridge, self).init()
            if self is None:
                return None
            self._owner = owner
            return self

        def togglePopover_(self, sender):
            with contextlib.suppress(Exception):
                self._owner.toggle()

        def userContentController_didReceiveScriptMessage_(self, controller, message):
            route(message.body(), self._owner._handlers)

    return _TrayBridge
