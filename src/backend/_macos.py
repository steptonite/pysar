"""macOS backend implementation: Quartz + rumps.

- HotkeyListener: CGEventTap dispatching user-assignable hotkey bindings
- Paster:         pbcopy + Cmd+V simulation via CGEvent, restores previous clipboard
- Tray:           rumps.App with «🌍 Languages» submenu
"""

import contextlib
import os
import subprocess
import threading
import time
from collections.abc import Callable

import Quartz
import rumps
from PyObjCTools import AppHelper

from ..config import (
    CLIPBOARD_RESTORE_DELAY,
    DEFAULT_HOTKEY,
    DEFAULT_LANG_HOTKEYS,
    LANG_SEED,
    MAX_PROFILE_SETS,
    MODE_LABELS,
    MODE_SHORTCUTS,
    MODES,
    MODIFIER_KEYCODES,
    PASTE_LAST_HOTKEY,
    PASTE_VERIFY_AX,
    binding_label,
    set_hotkey_label,
)
from ..i18n import strings, strip_emoji, t
from ..profiles import (
    PROMPT_TOKEN_BUDGET,
    STYLE_PRESETS,
    active_set_index,
    budget_usage,
    compose_prompt,
    meta_prompt,
)
from ..tray_state import (
    LANG_SHORT,
    SnapshotInputs,
    TrayKind,
    TrayState,
    build_snapshot,
    kind_from_legacy,
    state_from_pill,
)
from . import _permissions, tray_popover


def login_item_status() -> str | None:
    """Raw SMAppService status as a simple string: "enabled" | "requires_approval"
    | "not_registered" | "not_found" | "unknown", or None if it can't be read
    (not running as the .app / framework missing)."""
    try:
        from ServiceManagement import (
            SMAppService,
            SMAppServiceStatusEnabled,
            SMAppServiceStatusNotFound,
            SMAppServiceStatusNotRegistered,
            SMAppServiceStatusRequiresApproval,
        )

        return {
            SMAppServiceStatusEnabled: "enabled",
            SMAppServiceStatusRequiresApproval: "requires_approval",
            SMAppServiceStatusNotRegistered: "not_registered",
            SMAppServiceStatusNotFound: "not_found",
        }.get(SMAppService.mainAppService().status(), "unknown")
    except Exception:
        return None


def open_login_items_settings() -> None:
    """Open System Settings → General → Login Items so the user can flip on an
    unsigned app's pending (RequiresApproval) login-item registration."""
    with contextlib.suppress(Exception):
        from ServiceManagement import SMAppService

        SMAppService.openSystemSettingsLoginItems()


def set_login_item(enable: bool) -> bool:
    """Register/unregister this .app as a macOS login item via SMAppService
    (macOS 13+). Explicit opt-in only, fully reversible.

    Returns True when the item is registered — *including* the RequiresApproval
    state an unsigned app lands in: the registration is real, macOS just needs the
    user to confirm it in Login Items (we deep-link there). Works only as the
    installed .app bundle; a `make up` terminal run returns False and the caller
    surfaces an "add it manually" hint."""
    try:
        from ServiceManagement import SMAppService

        svc = SMAppService.mainAppService()
        if enable:
            ok, err = svc.registerAndReturnError_(None)
            if login_item_status() == "requires_approval":
                open_login_items_settings()  # unsigned: nudge the user to approve
                return True
            return bool(ok) and err is None
        ok, err = svc.unregisterAndReturnError_(None)
        return bool(ok) and err is None
    except Exception as e:
        print(f"⚠️ login item: {e}")
        return False


def login_item_enabled() -> bool | None:
    """Whether the login item is registered, syncing the menu/toggle to the real
    OS state on launch. Counts RequiresApproval as on, so the checkmark reflects
    the user's intent and no longer drifts off just because approval is pending
    (the bug where an unsigned app "enabled but didn't start at login"). None if
    it can't be read (not the .app)."""
    status = login_item_status()
    if status is None:
        return None
    return status in ("enabled", "requires_approval")


def _set_app_name(name: str) -> None:
    """Override the Dock/menu name of the running process. Must run before the
    NSApplication main menu is built (AppKit caches the name then). Framework
    python registers as org.python.python, so this is how it stops showing as
    "Python". Cosmetic — any failure is swallowed."""
    try:
        from Foundation import NSBundle, NSProcessInfo

        NSProcessInfo.processInfo().setProcessName_(name)
        bundle = NSBundle.mainBundle()
        info = bundle.localizedInfoDictionary() or bundle.infoDictionary()
        if info is not None:
            info["CFBundleName"] = name
            info["CFBundleDisplayName"] = name
    except Exception as e:
        print(f"⚠️ could not set app name: {e}")


# ── Hotkey ───────────────────────────────────────────────────────────────────
# Modifier name → CGEvent flag bit. ("option" is AppKit's "Alternate".)
def _mod_masks() -> dict[str, int]:
    return {
        "control": Quartz.kCGEventFlagMaskControl,
        "option": Quartz.kCGEventFlagMaskAlternate,
        "command": Quartz.kCGEventFlagMaskCommand,
        "shift": Quartz.kCGEventFlagMaskShift,
    }



def _status_icon_name(title: str) -> str:
    from ..config import STATUS_ICON_DEFAULT, STATUS_ICON_FILES

    t = (title or "").strip()
    for glyph, name in STATUS_ICON_FILES.items():
        if t.startswith(glyph):
            return name
    return STATUS_ICON_DEFAULT


def _mono_flag_path(title: str) -> str | None:
    """Path of the mono template PNG for a language-flag title, else None."""
    from pathlib import Path

    from ..config import MODE_ICONS

    for code, glyph in MODE_ICONS.items():
        if glyph == title:
            # 04.12 автор: моно-прапори «не відрізняються, нема впізнаваності»
            # (fr=it, de≈es≈th) → у смузі меню кольоровий чип, як у пігулці.
            for sub in ("flags", "flags_mono"):
                p = Path(__file__).resolve().parent / sub / f"{code}.png"
                if p.exists():
                    return str(p)
            return None
    return None


class HotkeyListener:
    """Global hotkey dispatch via a listen-only CGEventTap.

    Every hotkey is a binding {"keycode", "mods"} with an action ("__toggle__"
    for dictation, or a language code). Each binding is detected one of three
    ways, decided by its shape:
      • bare Caps Lock — its LED flag (AlphaShift). Toggles on every state change
        (1st tap → start, 2nd → stop). Shift-held events are skipped (macOS
        briefly clears AlphaShift on shift+caps → would mis-toggle).
      • bare modifier  — a right/left ⌘⌥⌃⇧ key. Fires only on a *clean tap*
        (pressed and released alone); used in a combo (⌘+arrow, ⌘+C) it's
        ignored, so the modifier still works normally elsewhere.
      • everything else — a key-down whose modifier set matches exactly. Covers
        ⌃⌥-letter combos and bare F-keys. OS auto-repeat is ignored.

    Bindings can be replaced live (set_bindings) — no relaunch — and the next
    keypress can be captured for the Settings UI (begin_capture).
    """

    def __init__(
        self,
        hotkey: dict | None = None,
        lang_hotkeys: list[dict] | None = None,
        set_hotkeys: list[dict] | None = None,
    ):
        self._on_toggle: Callable[[], None] | None = None
        self._on_mode: Callable[[str], None] | None = None
        self._on_set: Callable[[int], None] | None = None
        self._on_paste_last: Callable[[], None] | None = None
        self._capture: Callable[[dict], None] | None = None
        self._cap_pending: int | None = None  # a bare modifier seen down, awaiting up
        self._flag_bindings: list[dict] = []  # bare caps/modifier bindings
        self._key_bindings: list[dict] = []  # key-down bindings (combos, F-keys)
        self._tap = None  # CGEventTap handle, kept so we can re-enable it if macOS
        # disables it after a slow callback / a stalled run loop (see _callback).
        self.set_bindings(
            hotkey or dict(DEFAULT_HOTKEY), lang_hotkeys or DEFAULT_LANG_HOTKEYS, set_hotkeys
        )

    # ── Binding table ─────────────────────────────────────────────────────────
    def set_bindings(
        self, hotkey: dict, lang_hotkeys: list[dict], set_hotkeys: list[dict] | None = None
    ) -> None:
        """(Re)build the binding tables from settings. Safe to call live.
        Profile-set bindings carry a "set:<index>" action (⌃⌥<digit> combos)."""
        masks = _mod_masks()
        flag_b, key_b = [], []
        raw = (
            [{"action": "__toggle__", **hotkey}]
            + [
                {"action": h["action"], "keycode": h["keycode"], "mods": h.get("mods", [])}
                for h in lang_hotkeys
            ]
            + [
                {"action": h["action"], "keycode": h["keycode"], "mods": h.get("mods", [])}
                for h in (set_hotkeys or [])
            ]
            # ⌃⌘V "paste the last dictation again" — one fixed combo from config.
            + [{"action": "__paste_last__", **PASTE_LAST_HOTKEY}]
        )
        for b in raw:
            kc, mods = b["keycode"], list(b.get("mods") or [])
            if kc is None:  # unassigned language slot — no binding
                continue
            if not mods and kc == 57:  # bare Caps Lock
                flag_b.append({"action": b["action"], "keycode": kc, "kind": "caps", "down": False})
            elif not mods and kc in MODIFIER_KEYCODES:  # bare modifier (tap-only)
                flag_b.append(
                    {
                        "action": b["action"],
                        "keycode": kc,
                        "kind": "mod",
                        "mask": masks[MODIFIER_KEYCODES[kc]],
                        "down": False,
                        "armed": False,  # set on a clean press, cleared by any combo
                    }
                )
            else:  # key-down: combo or bare F-key
                key_b.append({"action": b["action"], "keycode": kc, "mods": set(mods)})
        self._flag_bindings, self._key_bindings = flag_b, key_b
        # Mask of every modifier bit, to tell "this modifier alone" from a combo.
        self._all_mod_mask = 0
        for m in masks.values():
            self._all_mod_mask |= m

    def begin_capture(self, on_captured: Callable[[dict], None]) -> None:
        """Capture the next keypress as a binding and hand {keycode,mods} to
        `on_captured` (invoked on the main thread). Used by the Settings UI."""
        self._cap_pending = None
        self._capture = lambda binding: AppHelper.callAfter(on_captured, binding)

    def _create_tap(self):
        """A listen-only keyboard tap, or None while Input Monitoring is denied."""
        event_mask = (1 << Quartz.kCGEventFlagsChanged) | (1 << Quartz.kCGEventKeyDown)
        return Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionListenOnly,
            event_mask,
            self._callback,
            None,
        )

    def start(
        self,
        on_toggle: Callable[[], None],
        on_mode: Callable[[str], None] | None = None,
        on_set: Callable[[int], None] | None = None,
        on_paste_last: Callable[[], None] | None = None,
    ) -> None:
        self._on_toggle = on_toggle
        self._on_mode = on_mode
        self._on_set = on_set
        self._on_paste_last = on_paste_last

        # Gate on the TCC verdict, not on tap creation: with Accessibility
        # granted CGEventTapCreate succeeds even while Input Monitoring is
        # denied — the tap exists but never receives a single event. Only
        # IOHIDCheckAccess tells the truth.
        if _permissions.input_monitoring_status() != _permissions.GRANTED:
            print(
                "⚠️ Input Monitoring not granted — hotkeys idle.\n"
                "   System Settings → Privacy & Security → Input Monitoring → Pysar.\n"
                "   Waiting for the permission…"
            )
            while _permissions.input_monitoring_status() != _permissions.GRANTED:
                time.sleep(2)
            print("✅ Input Monitoring granted — attaching hotkeys")

        tap = self._create_tap()
        while tap is None:
            # Granted, but the tap still won't come up (stale TCC row after a
            # re-signed build). Keep trying; a fresh grant fixes it live.
            time.sleep(2)
            tap = self._create_tap()

        self._tap = tap
        source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
        Quartz.CFRunLoopAddSource(
            Quartz.CFRunLoopGetCurrent(), source, Quartz.kCFRunLoopDefaultMode
        )
        Quartz.CGEventTapEnable(tap, True)
        print("✅ Hotkey listener started (hotkeys are configurable in Settings)")
        Quartz.CFRunLoopRun()

    # ── Event handling ────────────────────────────────────────────────────────
    @staticmethod
    def _mods_from_flags(flags: int) -> list[str]:
        return [name for name, mask in _mod_masks().items() if flags & mask]

    def _fire(self, action: str) -> None:
        if action == "__toggle__":
            if self._on_toggle:
                self._on_toggle()
        elif action == "__paste_last__":
            if self._on_paste_last:
                threading.Thread(target=self._on_paste_last, daemon=True).start()
        elif action.startswith("set:"):
            if self._on_set:
                self._on_set(int(action[4:]))
        elif self._on_mode:
            self._on_mode(action)

    def _callback(self, proxy, event_type, event, refcon):
        try:
            # macOS disables a listen-only tap if a callback runs long or the run
            # loop stalls (e.g. a TCC permission prompt during meeting-capture
            # start). It then delivers one final "disabled" event and goes silent —
            # the hotkey is dead until we switch it back on right here.
            if event_type in (
                Quartz.kCGEventTapDisabledByTimeout,
                Quartz.kCGEventTapDisabledByUserInput,
            ):
                if self._tap is not None:
                    Quartz.CGEventTapEnable(self._tap, True)
                    print("⚠️ hotkey tap was disabled by macOS — re-enabled")
                return event

            keycode = Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode)
            flags = Quartz.CGEventGetFlags(event)

            if self._capture is not None:
                self._handle_capture(event_type, keycode, flags)
                return event

            if event_type == Quartz.kCGEventFlagsChanged:
                shift_down = bool(flags & Quartz.kCGEventFlagMaskShift)
                # Any modifier event for a *different* key disarms a pending tap —
                # it means a second modifier joined, i.e. a combo is forming.
                for b in self._flag_bindings:
                    if b["kind"] == "mod" and b["down"] and b["keycode"] != keycode:
                        b["armed"] = False
                for b in self._flag_bindings:
                    if b["keycode"] != keycode:
                        continue
                    if b["kind"] == "caps":
                        down = bool(flags & Quartz.kCGEventFlagMaskAlphaShift)
                        if not shift_down and down != b["down"]:
                            self._fire(b["action"])
                        b["down"] = down
                    else:  # bare modifier — fire only on a clean tap (down then up,
                        # with no other key/modifier in between).
                        down = bool(flags & b["mask"])
                        if down and not b["down"]:
                            # Clean only if no *other* modifier is held right now.
                            other = flags & self._all_mod_mask & ~b["mask"]
                            b["armed"] = other == 0
                        elif not down and b["down"]:
                            if b["armed"]:
                                self._fire(b["action"])
                            b["armed"] = False
                        b["down"] = down

            elif event_type == Quartz.kCGEventKeyDown:
                repeat = Quartz.CGEventGetIntegerValueField(
                    event, Quartz.kCGKeyboardEventAutorepeat
                )
                if repeat:
                    return event
                # A real key press means any held modifier is being used in a combo,
                # not tapped — disarm every pending bare-modifier tap.
                for b in self._flag_bindings:
                    if b["kind"] == "mod":
                        b["armed"] = False
                mods = set(self._mods_from_flags(flags))
                for b in self._key_bindings:
                    if b["keycode"] == keycode and b["mods"] == mods:
                        self._fire(b["action"])
                        break
        except Exception as e:
            print(f"⚠️ hotkey callback: {e}")
        return event

    def _handle_capture(self, event_type, keycode, flags) -> None:
        """While capturing, resolve the user's next keypress into a binding.
        A key-down wins immediately (key + held modifiers); a bare modifier or
        Caps Lock is captured on its release (press → release with nothing in
        between), so the modifiers of a combo aren't mistaken for the binding."""
        if event_type == Quartz.kCGEventKeyDown:
            self._finish_capture(keycode, self._mods_from_flags(flags))
        elif event_type == Quartz.kCGEventFlagsChanged:
            if keycode == 57:  # Caps Lock — distinctive, capture at once
                self._finish_capture(57, [])
            elif keycode in MODIFIER_KEYCODES:
                mask = _mod_masks()[MODIFIER_KEYCODES[keycode]]
                if flags & mask:  # pressed down → remember, wait for release
                    self._cap_pending = keycode
                elif self._cap_pending == keycode:  # released bare → capture it
                    self._finish_capture(keycode, [])

    def _finish_capture(self, keycode: int, mods: list[str]) -> None:
        cb, self._capture, self._cap_pending = self._capture, None, None
        if cb:
            cb({"keycode": keycode, "mods": mods})


# ── Paste ────────────────────────────────────────────────────────────────────
_KEYCODE_V = 9  # virtual keycode for 'v', layout-independent
_KEYCODE_CMD = 0x37  # kVK_Command (left ⌘)


def _utf16_slices(text: str, size: int):
    """Yield `text` in slices of at most `size` code points. Cutting on a code
    point (never inside a Python str index) keeps surrogate pairs intact."""
    for i in range(0, len(text), size):
        yield text[i : i + size]


class Paster:
    # Verdict of the last Cmd+V ("inserted" / "failed" / "unknown"), see paste_text.
    last_verdict = "unknown"
    _last_external = None  # last non-Pysar frontmost app seen by capture_target

    """Delivers dictated text where it was started.

    Two strategies, in order:
      1. Accessibility (AX): write straight into the text element that was
         focused when recording began. This is focus-independent — the text
         lands in the right field even if the user has since switched to
         Spotlight or another window — and never touches the clipboard.
      2. Clipboard + Cmd+V fallback: only when AX can't insert (the app exposes
         no settable text element — common in Electron/terminals). Refocuses the
         target and verifies it before the keystroke; if focus can't be returned,
         the text is LEFT on the clipboard and the caller notifies the user.
    """

    @staticmethod
    def capture_target() -> dict:
        """Snapshot, at record start: the frontmost app *and* the focused AX text
        element. Returned as a dict for paste_text. Cheap and never raises."""
        from ..logsetup import log

        app = None
        with contextlib.suppress(Exception):
            from AppKit import NSWorkspace

            app = NSWorkspace.sharedWorkspace().frontmostApplication()
        ax = Paster._capture_focused_ax(app)
        name = app.localizedName() if app is not None else "?"
        log(f"capture_target: app={name} ax={'yes' if ax is not None else 'none'}")
        if app is not None and not Paster._is_self_app(app):
            Paster._last_external = app  # where "paste again" goes when our own UI is in front
        return {"app": app, "ax": ax, "name": name}

    @staticmethod
    def _is_self_app(app) -> bool:
        try:
            return int(app.processIdentifier()) == os.getpid()
        except Exception:
            return False

    @staticmethod
    def _target_for(app):
        if app is None or app.isTerminated():
            return None
        return {"app": app, "ax": Paster._capture_focused_ax(app), "name": app.localizedName() or "?"}

    @staticmethod
    def capture_paste_target() -> dict:
        """Target for "paste again": the frontmost app, or — when that is Pysar itself
        (popover / menu / pill click took the focus) — the last external app."""
        from ..pill import pick_paste_target

        cur = Paster.capture_target()
        return pick_paste_target(cur, Paster._is_self_app(cur.get("app")), Paster._last_external, Paster._target_for)

    @staticmethod
    def _capture_focused_ax(app):
        """The focused UI element *inside `app`* (a text field/area when the caret
        is in one), or None. Queries the app element by PID rather than the
        system-wide element — the latter returns NoValue for Chromium/Electron
        apps (Claude). For Electron we also poke AXManualAccessibility, which
        wakes Chromium's accessibility tree (it sleeps until an AT asks)."""
        from ..logsetup import log

        if app is None:
            return None
        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCreateApplication,
                AXUIElementSetAttributeValue,
                kAXFocusedUIElementAttribute,
            )

            app_el = AXUIElementCreateApplication(app.processIdentifier())
            # Wake Chromium's a11y tree (no-op / harmless on native apps).
            with contextlib.suppress(Exception):
                AXUIElementSetAttributeValue(app_el, "AXManualAccessibility", True)
            err, focused = AXUIElementCopyAttributeValue(app_el, kAXFocusedUIElementAttribute, None)
            if err == 0 and focused is not None:
                return focused
            log(f"_capture_focused_ax: no element (err={err})")
        except Exception as e:
            log(f"_capture_focused_ax: {e}")
        return None

    @staticmethod
    def _ax_insert(element, text: str) -> bool:
        """Insert `text` at the caret of `element` by setting its selected text
        (replaces any selection, like a real paste). Returns True only when the
        write is *verified* by reading the field value back — never just because
        the API returned 0. Only AXSelectedText is used to write — never AXValue,
        which would clobber the whole field. Unverified write → caller falls back
        to Cmd+V.

        Why verify: Electron/Chromium (Claude) returns err=0 from
        AXUIElementSetAttributeValue even when the text lands nowhere — the node
        we captured at record-start is stale/detached by paste time. A blind
        "OK" then lies to the user (status says ✓ → Claude, field stays empty).

        Logs the element role and whether the field reports AXSelectedText/AXValue
        as settable, so we can tell from the log whether AX is viable per app."""
        from ..logsetup import log

        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementIsAttributeSettable,
                AXUIElementSetAttributeValue,
                kAXRoleAttribute,
                kAXSelectedTextAttribute,
                kAXValueAttribute,
            )

            _, role = AXUIElementCopyAttributeValue(element, kAXRoleAttribute, None)
            _, sel_settable = AXUIElementIsAttributeSettable(
                element, kAXSelectedTextAttribute, None
            )
            _, val_settable = AXUIElementIsAttributeSettable(element, kAXValueAttribute, None)
            log(
                f"_ax_insert: role={role} selText_settable={sel_settable} value_settable={val_settable}"
            )

            def _value() -> str | None:
                err, v = AXUIElementCopyAttributeValue(element, kAXValueAttribute, None)
                return v if err == 0 and isinstance(v, str) else None

            before = _value()

            # Chromium/Electron ignores AXSelectedText when it has no concrete
            # insertion point (the field isn't first-responder while we're in the
            # background). Seed the caret at end-of-value first via a zero-length
            # AXSelectedTextRange — that's what makes the subsequent write land.
            with contextlib.suppress(Exception):
                from ApplicationServices import (
                    AXValueCreate,
                    kAXSelectedTextRangeAttribute,
                    kAXValueCFRangeType,
                )

                end = len(before) if before is not None else 0
                rng = AXValueCreate(kAXValueCFRangeType, (end, 0))
                if rng is not None:
                    AXUIElementSetAttributeValue(element, kAXSelectedTextRangeAttribute, rng)

            err = AXUIElementSetAttributeValue(element, kAXSelectedTextAttribute, text)
            if err != 0:
                log(f"_ax_insert: AXSelectedText set failed err={err}")
                return False

            # err==0 is not enough — confirm the value actually changed. We can't
            # read it back → can't trust the write (Cmd+V is safer). Poll, since
            # the a11y tree updates async.
            if before is None:
                log("_ax_insert: value unreadable → can't verify, fall back to Cmd+V")
                return False
            needle = text.strip()[:24]
            for _ in range(15):  # ~0.3 s
                after = _value()
                if after is not None and after != before and (not needle or needle in after):
                    log("_ax_insert: OK via AXSelectedText (verified)")
                    return True
                time.sleep(0.02)
            log("_ax_insert: set returned 0 but value unchanged → fall back to Cmd+V")
        except Exception as e:
            log(f"_ax_insert: {e}")
        return False

    @staticmethod
    def _ax_value(element) -> str | None:
        """Current AXValue of a field, or None when it can't be read."""
        try:
            from ApplicationServices import AXUIElementCopyAttributeValue, kAXValueAttribute

            err, v = AXUIElementCopyAttributeValue(element, kAXValueAttribute, None)
            return v if err == 0 and isinstance(v, str) else None
        except Exception:
            return None

    @staticmethod
    def _frontmost_pid():
        """PID of the app frontmost right now, or None. Used to verify focus
        actually returned to the dictation target before we fire Cmd+V."""
        try:
            from AppKit import NSWorkspace

            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            return app.processIdentifier() if app is not None else None
        except Exception:
            return None

    @staticmethod
    def _overlay_capturing_keys() -> str | None:
        """Name of a system overlay (Spotlight, Siri) showing an on-screen
        window right now, or None. Such overlays float *over* the frontmost
        app: NSWorkspace.frontmostApplication() still reports the app behind
        them (Claude), so a frontmost-pid check passes — yet the overlay eats
        the keyboard and Cmd+V lands in *it*, not the field. Detect via the
        window list and refuse to paste rather than dump text into Spotlight."""
        try:
            from Quartz import (
                CGWindowListCopyWindowInfo,
                kCGNullWindowID,
                kCGWindowListOptionOnScreenOnly,
            )

            overlays = {"Spotlight", "Siri", "SiriNCService"}
            info = (
                CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID) or []
            )
            for w in info:
                owner = w.get("kCGWindowOwnerName")
                layer = w.get("kCGWindowLayer", 0)
                # overlays sit above normal windows (layer 0); a visible
                # Spotlight panel is a real on-screen window at a high layer.
                if owner in overlays and layer and layer > 0:
                    return owner
        except Exception:
            pass
        return None

    def _refocus_target(self, target) -> bool:
        """Bring `target` back to the front and confirm it actually became
        frontmost. macOS 14+ often *silently ignores* programmatic activation of
        a non-frontmost app, so we must verify rather than assume — otherwise a
        Cmd+V lands in whatever stole focus (Spotlight, another window).

        Returns True only when `target` is verified frontmost. None target means
        "paste wherever we are" (no specific window to honor) → treated as ok."""
        if target is None:
            return True
        want = target.processIdentifier()
        try:
            target.activateWithOptions_(2)  # NSApplicationActivateIgnoringOtherApps
        except Exception as e:
            print(f"⚠️ could not refocus paste target: {e}")
        # Poll until the target is really frontmost (activation is async and can
        # lag under memory pressure), up to ~0.6 s, then give up.
        for _ in range(30):
            if self._frontmost_pid() == want:
                return True
            time.sleep(0.02)
        return False

    def paste_text(self, text: str, target=None) -> bool:
        """Deliver `text` to `target`. Returns True if it landed in the field
        (via AX or Cmd+V), False if it could only be left on the clipboard for a
        manual ⌘V (focus could not be returned and AX was unavailable). The
        caller surfaces that to the user with a visible notification."""
        from ..logsetup import log

        # `target` is the dict from capture_target; tolerate a bare app / None
        # (older callers, tests) so the AX path is simply skipped.
        if isinstance(target, dict):
            app, ax, name = target.get("app"), target.get("ax"), target.get("name", "?")
        else:
            app, ax, name = target, None, "?"
        log(f"paste_text: target={name} ax={'yes' if ax is not None else 'none'} len={len(text)}")

        # 1) AX first: write straight into the focused field. Focus-independent,
        # no clipboard, lands exactly where dictation began. Best case.
        # Re-resolve the focused element *now* rather than trusting the handle
        # captured at record-start — by paste time (seconds later) a Chromium/
        # Electron node is often stale/detached and silently rejects the write.
        # An app-level AXFocusedUIElement query is per-app, so it still returns
        # Claude's textarea even while we're sitting in Spotlight.
        if ax is not None:
            fresh = self._capture_focused_ax(app) if app is not None else None
            if self._ax_insert(fresh if fresh is not None else ax, text):
                return True

        # 2) Clipboard + Cmd+V fallback (app has no settable AX text element).
        payload = text.encode("utf-8")
        saved = self._read_clipboard()
        self._write_clipboard(payload)

        # Restore focus to the app we were dictating into before pasting. A long
        # transcription gives the user time to click away. If we can't verify the
        # target is frontmost again, we DON'T paste — the text stays on the
        # clipboard so the user can ⌘V it into the right place themselves.
        if not self._refocus_target(app):
            log("paste_text: focus not returned and AX unavailable → left on clipboard")
            return False  # leave `payload` on the clipboard; do NOT restore `saved`

        # Even with the target frontmost, a Spotlight/Siri overlay may be
        # floating above it, invisibly grabbing the keyboard. Cmd+V would land
        # there, not in the field — so refuse and leave the text on the
        # clipboard for the user to ⌘V once they dismiss the overlay.
        overlay = self._overlay_capturing_keys()
        if overlay is not None:
            log(f"paste_text: {overlay} overlay grabbing keys → left on clipboard")
            return False  # leave `payload` on the clipboard; do NOT restore `saved`

        # 🔴 07.08.2026 — DO NOT gate this Cmd+V on an AX "is the focused element
        # editable" reading without first measuring what _is_editable() answers
        # for the apps dictation actually lands in (Claude/Electron, browsers,
        # native fields). Such a gate was added and reverted the same hour,
        # unmeasured, alongside the no_speech_prob trim: a false "not editable"
        # silently sends the WHOLE take to the clipboard and the user just sees
        # an empty field. The "beeps with nowhere to paste" bug stays open; the
        # fix must be proven against a real focus reading first.
        log("paste_text: pasting via Cmd+V")
        self.last_verdict = "unknown"
        # Honest paste (04.12.2026): read the focused field's value before and after
        # ⌘V. Only a *readable and unchanged* field counts as a failed paste — an
        # unreadable one (Electron, terminals) is "unknown" and treated as inserted,
        # per the 07.08 rule above (never send a whole take to the clipboard on no
        # evidence). Switch: config.PASTE_VERIFY_AX.
        verify_el, before = None, None
        if PASTE_VERIFY_AX and ax is not None and app is not None:
            with contextlib.suppress(Exception):
                verify_el = self._capture_focused_ax(app)
                before = self._ax_value(verify_el) if verify_el is not None else None

        # Don't paste until our text is actually on the clipboard. Under memory
        # pressure (8 GB + Resolve/PS) the pbcopy write lags, and pressing Cmd+V
        # early grabs stale content — the old clipboard or a previous dictation.
        # Poll instead of a fixed sleep so it's correct whether fast or slow.
        for _ in range(50):  # up to ~1 s
            if self._read_clipboard() == payload:
                break
            time.sleep(0.02)

        self._press_cmd_v()

        if before is not None:
            from ..pill import judge_paste

            after = before
            for _ in range(30):  # up to ~0.6 s for the field to reflect the paste
                time.sleep(0.02)
                after = self._ax_value(verify_el)
                if after is not None and after != before:
                    break
            self.last_verdict = judge_paste(before, after, text)
            log(f"paste_text: verdict={self.last_verdict}")
            if self.last_verdict == "failed":
                return False  # text stays on the clipboard; caller shows the toast

        # Restore the previous clipboard only after the front app has had time to
        # read the paste; restoring too early swaps the old text back in before
        # it's consumed (the other half of the same race). Do it off the hot path
        # in a background thread so dictation isn't blocked by the restore delay —
        # the caller can accept the next Caps-Lock tap immediately.
        def _restore() -> None:
            time.sleep(CLIPBOARD_RESTORE_DELAY)
            try:
                self._write_clipboard(saved)
            except Exception as e:
                print(f"⚠️ failed to restore clipboard: {e}")

        threading.Thread(target=_restore, daemon=True).start()
        return True

    @staticmethod
    def _read_clipboard() -> bytes:
        return subprocess.run(["pbpaste"], capture_output=True).stdout

    @staticmethod
    def _write_clipboard(data: bytes) -> None:
        subprocess.run(["pbcopy"], input=data, check=True)

    @staticmethod
    def _press_cmd_v() -> None:
        # Press ⌘ as a *real key* (down → V down → V up → ⌘ up) rather than just
        # tagging the V events with a Command flag. Flag-only synthesis leaves no
        # explicit "Command released" signal, so the target app keeps Command
        # logically held after the paste — beeps on every key, tabs need a
        # double-click, and Space becomes ⌘Space (opens Spotlight, so the next
        # dictation lands there). The matching ⌘-up event below guarantees the
        # modifier is cleared. Private source state keeps it isolated from the
        # physical keyboard.
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        cmd = Quartz.kCGEventFlagMaskCommand

        cmd_down = Quartz.CGEventCreateKeyboardEvent(src, _KEYCODE_CMD, True)
        Quartz.CGEventSetFlags(cmd_down, cmd)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, cmd_down)
        time.sleep(0.005)

        down = Quartz.CGEventCreateKeyboardEvent(src, _KEYCODE_V, True)
        Quartz.CGEventSetFlags(down, cmd)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
        time.sleep(0.01)

        up = Quartz.CGEventCreateKeyboardEvent(src, _KEYCODE_V, False)
        Quartz.CGEventSetFlags(up, cmd)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
        time.sleep(0.005)

        # Release Command explicitly with cleared flags — this is the signal the
        # earlier flag-only version was missing, and what kept Command "stuck".
        cmd_up = Quartz.CGEventCreateKeyboardEvent(src, _KEYCODE_CMD, False)
        Quartz.CGEventSetFlags(cmd_up, 0)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, cmd_up)

    @staticmethod
    def type_text(text: str) -> None:
        """Type `text` straight into the focused field as synthetic Unicode key
        events — no clipboard, no Command modifier. Used by streaming dictation to
        insert each sentence as it's transcribed, so nothing clobbers the user's
        clipboard mid-dictation.

        Goes wherever the keyboard focus is (same as the user typing). A *private*
        event source keeps it isolated from the physical keyboard (the same
        isolation lesson as the Cmd+V fix). Long strings are posted in small
        UTF-16 slices — CGEventKeyboardSetUnicodeString truncates an over-long
        buffer, so we keep each event short."""
        if not text:
            return
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        for chunk in _utf16_slices(text, 16):
            units = len(chunk.encode("utf-16-le")) // 2  # surrogate-pair safe length
            down = Quartz.CGEventCreateKeyboardEvent(src, 0, True)
            Quartz.CGEventKeyboardSetUnicodeString(down, units, chunk)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
            up = Quartz.CGEventCreateKeyboardEvent(src, 0, False)
            Quartz.CGEventKeyboardSetUnicodeString(up, units, chunk)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
            time.sleep(0.01)

    @staticmethod
    def has_editable_focus(target=None) -> bool:
        """Best-effort: can we safely type a streaming sentence into the keyboard
        focus *right now*? Streaming types blind via CGEvent — wherever focus is —
        so before each sentence we check there's a real text field to land in. No
        field → the caller buffers the sentence on the clipboard instead.

        Biased so the normal path is never silently swallowed:
          • A Spotlight/Siri overlay grabbing the keyboard → False (typing would
            land in it — exactly the bug we're fixing).
          • Still in the app dictation started in (same PID as `target`) → True,
            unconditionally. The field is there; this protects Claude/Electron,
            whose AX roles we can't always read, on the main path.
          • Switched elsewhere → True only if the new frontmost app's focused
            element is an editable text control (a web page / Finder / the desktop
            reads as non-editable → buffer).
        """
        from ..logsetup import log

        if Paster._overlay_capturing_keys() is not None:
            return False
        front = None
        with contextlib.suppress(Exception):
            from AppKit import NSWorkspace

            front = NSWorkspace.sharedWorkspace().frontmostApplication()
        if front is None:
            return False
        # Same app we started in → trust it (don't depend on flaky Electron roles).
        start_app = target.get("app") if isinstance(target, dict) else None
        if start_app is not None:
            with contextlib.suppress(Exception):
                if front.processIdentifier() == start_app.processIdentifier():
                    # Finder / власне вікно Писаря — не «довіряти»: там поля нема (05.12).
                    return Paster.classify_focus(target) != "not_text"
        el = Paster._capture_focused_ax(front)
        if el is None:
            log("has_editable_focus: no focused element → no field")
            return False
        return Paster._is_editable(el)

    @staticmethod
    def classify_focus(target=None) -> str:
        """«text» | «not_text» | «unknown»: чи є куди вставляти в застосунку-цілі
        (Finder, стіл, власне вікно Писаря → «not_text»). Ніколи не кидає."""
        from ..logsetup import log
        from ..pill import classify_focus as _classify

        try:
            app = target.get("app") if isinstance(target, dict) else target
            if app is None:
                return "unknown"
            bundle = None
            with contextlib.suppress(Exception):
                bundle = str(app.bundleIdentifier() or "")
            is_self = False
            with contextlib.suppress(Exception):
                is_self = int(app.processIdentifier()) == os.getpid()
            role, writable = None, False
            if not is_self:  # AX власного процесу з тла може зависнути — не питаємо
                el = Paster._capture_focused_ax(app)
                if el is not None:
                    from ApplicationServices import (
                        AXUIElementCopyAttributeValue,
                        AXUIElementIsAttributeSettable,
                        kAXRoleAttribute,
                        kAXSelectedTextAttribute,
                        kAXValueAttribute,
                    )

                    _, role = AXUIElementCopyAttributeValue(el, kAXRoleAttribute, None)
                    _, sel = AXUIElementIsAttributeSettable(el, kAXSelectedTextAttribute, None)
                    _, val = AXUIElementIsAttributeSettable(el, kAXValueAttribute, None)
                    writable = bool(sel) or bool(val)
            verdict = _classify(bundle, is_self, role, writable)
            log(f"classify_focus: app={bundle} self={is_self} role={role} writable={writable} → {verdict}")
            return verdict
        except Exception as e:  # noqa: BLE001
            log(f"classify_focus: {e}")
            return "unknown"

    @staticmethod
    def _is_editable(element) -> bool:
        """True when `element` is a text-entry control: a known editable role, or
        it reports AXValue/AXSelectedText as settable. Web areas and other
        containers read as non-editable. On any read error, assume editable so the
        live-typing path is never wrongly blocked."""
        from ..logsetup import log

        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementIsAttributeSettable,
                kAXRoleAttribute,
                kAXSelectedTextAttribute,
                kAXValueAttribute,
            )

            _, role = AXUIElementCopyAttributeValue(element, kAXRoleAttribute, None)
            if role in _EDITABLE_ROLES:
                return True
            _, sel = AXUIElementIsAttributeSettable(element, kAXSelectedTextAttribute, None)
            _, val = AXUIElementIsAttributeSettable(element, kAXValueAttribute, None)
            log(f"_is_editable: role={role} selText_settable={sel} value_settable={val}")
            return bool(sel) or bool(val)
        except Exception as e:
            log(f"_is_editable: {e}")
            return True

    def set_clipboard(self, text: str) -> None:
        """Put `text` on the system clipboard. Used by streaming buffer mode when
        there's no field to type into — the user pastes it manually with ⌘V."""
        self._write_clipboard(text.encode("utf-8"))


# Text-entry AX roles that streaming may type into (see Paster._is_editable).
_EDITABLE_ROLES = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}


# ── Tray ─────────────────────────────────────────────────────────────────────
class Tray:
    """Menu-bar tray via rumps. All modes live under the «🌍 Languages» submenu."""

    def __init__(
        self,
        modes: list[tuple[str, str]],
        current_mode: str,
        on_mode_select: Callable[[str], None],
        save_recordings: bool = False,
        keep_last: int = 10,
        keep_last_options: tuple[int, ...] = (5, 10, 20),
        on_toggle_save: Callable[[bool], None] | None = None,
        on_set_keep_last: Callable[[int], None] | None = None,
        tts_dataset: bool = False,
        on_toggle_dataset: Callable[[bool], None] | None = None,
        dataset_dir: str | None = None,
        recordings_dir: str | None = None,
        meetings_dir: str | None = None,
        profiles: list[dict] | None = None,
        active_profiles: dict[str, list[str]] | None = None,
        on_toggle_profile: Callable[[str, str, bool], None] | None = None,
        on_import_profiles: Callable[[str], tuple] | None = None,
        on_save_profile: Callable[[str, str, str, str | None, str | None], tuple] | None = None,
        on_delete_profile: Callable[[str, str], list] | None = None,
        mics: list[str] | None = None,
        current_mic: str | None = None,
        on_select_mic: Callable[[str | None], None] | None = None,
        launch_at_login: bool = False,
        on_toggle_login: Callable[[bool], None] | None = None,
        ui_theme: str = "auto",
        on_set_theme: Callable[[str], None] | None = None,
        ui_lang: str = "uk",
        on_set_lang: Callable[[str], None] | None = None,
        dictation_mode: str = "batch",
        on_set_dictation_mode: Callable[[str], None] | None = None,
        sound_cues: bool = True,
        sound_cues_volume: str = "normal",
        on_set_sound_cues: Callable[[bool], None] | None = None,
        on_set_sound_cues_volume: Callable[[str], None] | None = None,
        sound_cues_meeting: bool = True,
        on_set_sound_cues_meeting: Callable[[bool], None] | None = None,
        whisper_mode: bool = False,
        on_set_whisper_mode: Callable[[bool], None] | None = None,
        hotkey: dict | None = None,
        lang_hotkeys: list[dict] | None = None,
        on_capture_hotkey: Callable[[str], None] | None = None,
        on_clear_hotkey: Callable[[str], None] | None = None,
        profile_sets: list[dict] | None = None,
        on_save_set: Callable[[int | None, str, list], tuple] | None = None,
        on_delete_set: Callable[[int], list] | None = None,
        on_activate_set: Callable[[int], None] | None = None,
        on_toggle_meeting: Callable[[], None] | None = None,
        meeting_capture_mic: bool = True,
        meeting_save_file: bool = True,
        meeting_on_top: bool = False,
        meeting_mode: str | None = None,
        meeting_prompt: str = "",
        meeting_prompt_source: str = "custom",
        meeting_source_mode: str = "off",
        meeting_hidden: bool = False,
        meeting_island_opacity: float = 0.92,
        meeting_keep_last: int = 0,
        meeting_keep_options: tuple[int, ...] = (),
        on_set_meeting_keep: Callable[[int], None] | None = None,
        on_set_meeting_mic: Callable[[bool], None] | None = None,
        on_set_meeting_save: Callable[[bool], None] | None = None,
        on_set_meeting_on_top: Callable[[bool], None] | None = None,
        on_set_meeting_lang: Callable[[str | None], None] | None = None,
        on_set_meeting_prompt: Callable[[str], None] | None = None,
        on_set_meeting_prompt_source: Callable[[str], None] | None = None,
        on_set_meeting_source_mode: Callable[[str], None] | None = None,
        meeting_diarize: bool = True,
        ft_diarize: bool = False,
        diar_status_provider: Callable[[], dict] | None = None,
        on_set_meeting_diarize: Callable[[bool], None] | None = None,
        on_set_ft_diarize: Callable[[bool], None] | None = None,
        diar_speakers: int = 0,
        on_set_diar_speakers: Callable[[int], None] | None = None,
        thermal_mode: str = "normal",
        on_set_thermal_mode: Callable[[str], None] | None = None,
        diar_mic: bool = False,
        on_set_diar_mic: Callable[[bool], None] | None = None,
        thermal_meeting: bool = True,
        on_set_thermal_meeting: Callable[[bool], None] | None = None,
        thermal_ft: bool = True,
        on_set_thermal_ft: Callable[[bool], None] | None = None,
        on_diar_install: Callable | None = None,
        on_set_meeting_hidden: Callable[[bool], None] | None = None,
        on_set_meeting_opacity: Callable[[float], None] | None = None,
        ft_prompt: str = "",
        ft_prompt_source: str = "auto",
        on_set_ft_prompt: Callable[[str], None] | None = None,
        on_set_ft_prompt_source: Callable[[str], None] | None = None,
        saved_prompts: list | None = None,
        on_save_saved_prompt: Callable[[str, str], None] | None = None,
        on_delete_saved_prompt: Callable[[str], None] | None = None,
        enhance_enabled: bool = False,
        enhance_model: str = "",
        enhance_style: str = "custom",
        on_set_enhance_enabled: Callable[[bool], None] | None = None,
        on_set_enhance_model: Callable[[str], None] | None = None,
        on_set_enhance_style: Callable[[str], None] | None = None,
        enhance_status_provider: Callable[[], dict] | None = None,
        on_set_transcripts_dir: Callable[[str], None] | None = None,
        on_hist_set_last: Callable[[str], None] | None = None,
        on_paste_last: Callable[[], None] | None = None,
        on_pill_action: Callable[[str], None] | None = None,
        last_provider: Callable[[], object] | None = None,
        on_start_whisper: Callable[[], None] | None = None,
    ):
        # Name the app *before* rumps builds NSApplication below — AppKit reads
        # the bundle/process name once, when the main menu is first created, so a
        # later override (e.g. in run()) is ignored. "Custom" makes clear this is
        # our own bundle id, not a system-provided one.
        _set_app_name("Pysar")

        self._current = current_mode
        self._on_mode_select = on_mode_select
        self._on_toggle_save = on_toggle_save
        self._on_set_keep_last = on_set_keep_last
        self._on_toggle_dataset = on_toggle_dataset
        self._recordings_dir = recordings_dir
        self._meetings_dir = meetings_dir
        self._profiles = profiles or []
        # active_profiles: {lang: [names]} — one toggled-on group per language.
        self._active_by_lang = {lng: set(v) for lng, v in (active_profiles or {}).items()}
        self._on_toggle_profile = on_toggle_profile
        self._on_import_profiles = on_import_profiles
        self._on_save_profile = on_save_profile
        self._on_delete_profile = on_delete_profile
        self._current_mic = current_mic
        self._on_select_mic = on_select_mic
        self._on_toggle_login = on_toggle_login
        # Plain mirrors of the settings state — the Settings window reads these
        # via _settings_state() each time it opens, so it's never stale.
        self._save_recordings = save_recordings
        self._tts_dataset = tts_dataset
        self._dataset_dir = dataset_dir
        self._keep_last = keep_last
        self._keep_last_options = keep_last_options
        self._mics = mics or []
        self._launch_at_login = launch_at_login
        self._ui_theme = ui_theme
        self._on_set_theme = on_set_theme
        self._ui_lang = ui_lang
        self._on_set_lang = on_set_lang
        self._dictation_mode = dictation_mode
        self._on_set_dictation_mode = on_set_dictation_mode
        self._sound_cues = sound_cues
        self._sound_cues_volume = sound_cues_volume
        self._on_set_sound_cues = on_set_sound_cues
        self._on_set_sound_cues_volume = on_set_sound_cues_volume
        self._sound_cues_meeting = sound_cues_meeting
        self._on_set_sound_cues_meeting = on_set_sound_cues_meeting
        self._whisper_mode = whisper_mode
        self._on_set_whisper_mode = on_set_whisper_mode
        self._hotkey = hotkey or dict(DEFAULT_HOTKEY)
        self._lang_hotkeys = lang_hotkeys or [dict(h) for h in DEFAULT_LANG_HOTKEYS]
        self._on_capture_hotkey = on_capture_hotkey
        self._on_clear_hotkey = on_clear_hotkey
        self._profile_sets = profile_sets if profile_sets is not None else []
        self._on_save_set = on_save_set
        self._on_delete_set = on_delete_set
        self._on_activate_set = on_activate_set
        self._on_toggle_meeting = on_toggle_meeting
        # Meeting / "Transcribe everything" settings — plain mirrors, same pattern
        # as the dictation ones; the Settings screen reads them via _settings_state.
        self._modes = list(modes)  # (code, label) — reused for the language picker
        self._meeting_capture_mic = meeting_capture_mic
        self._meeting_save_file = meeting_save_file
        self._meeting_on_top = meeting_on_top
        self._meeting_mode = meeting_mode
        self._meeting_prompt = meeting_prompt
        self._meeting_prompt_source = meeting_prompt_source
        self._meeting_source_mode = meeting_source_mode
        self._meeting_hidden = meeting_hidden
        self._meeting_island_opacity = meeting_island_opacity
        self._on_set_meeting_mic = on_set_meeting_mic
        self._on_set_meeting_save = on_set_meeting_save
        # Meeting recordings rotate on their own count (0 = keep everything) —
        # see recordings.prune_meetings.
        self._meeting_keep_last = meeting_keep_last
        self._meeting_keep_options = meeting_keep_options
        self._on_set_meeting_keep = on_set_meeting_keep
        self._on_set_meeting_on_top = on_set_meeting_on_top
        self._on_set_meeting_lang = on_set_meeting_lang
        self._on_set_meeting_prompt = on_set_meeting_prompt
        self._on_set_meeting_prompt_source = on_set_meeting_prompt_source
        self._on_set_meeting_source_mode = on_set_meeting_source_mode
        # Розділення спікерів усередині каналу (діаризація після Стоп). Моделі
        # докачуються на вимогу, тож поруч зі значенням живе стан установки —
        # вікно налаштувань має показувати ПРОЦЕС, а не мовчати три хвилини.
        self._meeting_diarize = meeting_diarize
        self._ft_diarize = ft_diarize
        self._diar_status_provider = diar_status_provider
        self._on_set_meeting_diarize = on_set_meeting_diarize
        self._on_set_ft_diarize = on_set_ft_diarize
        self._diar_speakers = int(diar_speakers or 0)
        self._on_set_diar_speakers = on_set_diar_speakers
        self._thermal_mode = str(thermal_mode or "normal")
        self._on_set_thermal_mode = on_set_thermal_mode
        self._diar_mic = bool(diar_mic)
        self._on_set_diar_mic = on_set_diar_mic
        self._thermal_meeting = bool(thermal_meeting)
        self._on_set_thermal_meeting = on_set_thermal_meeting
        self._thermal_ft = bool(thermal_ft)
        self._on_set_thermal_ft = on_set_thermal_ft
        self._on_diar_install = on_diar_install
        self._diar_busy = False
        self._diar_progress = ""
        self._diar_status_cache: dict | None = None
        self._on_set_meeting_hidden = on_set_meeting_hidden
        self._on_set_meeting_opacity = on_set_meeting_opacity
        self._enhance_enabled = enhance_enabled
        self._enhance_model = enhance_model
        self._enhance_style = enhance_style
        self._on_set_enhance_enabled = on_set_enhance_enabled
        self._on_set_enhance_model = on_set_enhance_model
        self._on_set_enhance_style = on_set_enhance_style
        self._enhance_status_provider = enhance_status_provider
        # Probing Ollama is a blocking HTTP round-trip, and _settings_state() is
        # rebuilt on every UI push — including the 1 Hz progress ticks of a
        # hours-long file transcription. Probe once per window open and serve
        # the cached answer to every later push.
        self._enhance_status_cache: dict | None = None
        self._on_set_transcripts_dir = on_set_transcripts_dir
        self._on_hist_set_last = on_hist_set_last
        self._settings_window = None  # built lazily on first open
        # File-transcription queue (Settings → "Transcribe a file"). Lives on
        # the app object so it keeps running with the settings window closed.
        self._ft_queue = None
        self._ft_lang: str | None = None  # None → follow the dictation language
        # Context source for the whisper prompt: "auto" uses the active speech
        # profiles of the file's language; "custom" uses a free-text hint.
        self._ft_prompt_source = (
            ft_prompt_source if ft_prompt_source in ("auto", "custom") else "auto"
        )
        self._ft_prompt = ft_prompt
        self._on_set_ft_prompt = on_set_ft_prompt
        self._on_set_ft_prompt_source = on_set_ft_prompt_source
        self._saved_prompts = [dict(p) for p in (saved_prompts or [])]
        self._on_save_saved_prompt = on_save_saved_prompt
        self._on_delete_saved_prompt = on_delete_saved_prompt
        self._ft_last_push = 0.0  # progress → UI push throttle (1 Hz)
        self._ft_last_state = "idle"  # queue state at the last UI push
        self._hud = None  # streaming status overlay, built lazily on first show
        self._on_paste_last = on_paste_last
        self._on_pill_action = on_pill_action
        self._esc = None  # EscMonitor, armed only while a take is alive
        self._popover = None  # tray popover (tray_popover.py); None → classic rumps menu
        # Tray v4 state — the ONE source of truth for the popover hero (tray_state.py).
        self._tstate = TrayState()
        self._meeting_mode = "idle"  # idle | active | stopping
        self._meeting_since: float | None = None
        self._last_provider = last_provider  # () -> pill.LastDictation | None
        self._on_start_whisper = on_start_whisper
        self._wake_obs = None  # retained NSWorkspace wake-notification token

        self._app = rumps.App("🎙", quit_button=self._t("tray.quit"))
        self._status = rumps.MenuItem(self._t("tray.ready"))
        self._hint = rumps.MenuItem(
            self._t(
                "tray.hotkey", label=binding_label(self._hotkey["keycode"], self._hotkey["mods"])
            )
        )

        self._mode_items: dict[str, rumps.MenuItem] = {}
        for code, label in modes:
            item = rumps.MenuItem(label, callback=self._make_callback(code))
            # Show the Ctrl+Option shortcut greyed on the right (native key-equivalent
            # rendering). It also works as a real shortcut while our window is key;
            # the global combo is handled by the event tap regardless.
            letter = MODE_SHORTCUTS.get(code)
            if letter:
                with contextlib.suppress(Exception):
                    from AppKit import NSEventModifierFlagControl, NSEventModifierFlagOption

                    mi = item._menuitem
                    mi.setKeyEquivalent_(letter.lower())
                    mi.setKeyEquivalentModifierMask_(
                        NSEventModifierFlagControl | NSEventModifierFlagOption
                    )
            self._mode_items[code] = item
        self._refresh_checkmarks()

        self._lang_submenu = rumps.MenuItem(self._t("tray.languages"))
        for code, _ in modes:
            self._lang_submenu.add(self._mode_items[code])

        self._profiles_submenu = rumps.MenuItem(self._t("tray.profiles"))
        self._populate_profiles_menu()

        self._settings_item = rumps.MenuItem(self._t("tray.settings"), callback=self._open_settings)
        self._stop_item = rumps.MenuItem(self._t("tray.stopDictation"), callback=self._stop_clicked)
        # Temporary home of "paste again" until the v4 tray (04.12.2026).
        self._paste_last_item = rumps.MenuItem(
            self._t(
                "tray.pasteLast",
                keys=binding_label(PASTE_LAST_HOTKEY["keycode"], PASTE_LAST_HOTKEY["mods"]),
            ),
            callback=self._paste_last_clicked,
        )

        # "Transcribe everything" — a separate on/off capture of system audio + mic
        # into a live transcript window (meetings, calls), independent of dictation.
        self._meeting_item = rumps.MenuItem(
            self._meeting_start_title(),
            callback=self._toggle_meeting if self._on_toggle_meeting else None,
        )

        self._app.menu = [
            self._status,
            self._hint,
            None,
            self._lang_submenu,
            self._profiles_submenu,
            self._stop_item,
            self._meeting_item,
            self._paste_last_item,
            self._settings_item,
            None,
        ]

    def _t(self, key: str, **kw) -> str:
        """Localized UI string in the current app language (see i18n.py)."""
        return t(self._ui_lang, key, **kw)

    def _stop_clicked(self, _sender) -> None:
        if self._on_pill_action:
            threading.Thread(target=self._on_pill_action, args=("stop",), daemon=True).start()

    def _sync_stop_item(self) -> None:
        """«Зупинити диктовку» is in the menu only while a take is open (main thread)."""
        with contextlib.suppress(Exception):
            from ..tray_state import can_stop_dictation

            self._stop_item._menuitem.setHidden_(not can_stop_dictation(self._tstate))

    def _paste_last_clicked(self, _sender) -> None:
        if self._on_paste_last:
            threading.Thread(target=self._on_paste_last, daemon=True).start()

    # ── Transcribe everything ─────────────────────────────────────────────────
    def _toggle_meeting(self, _sender) -> None:
        if self._on_toggle_meeting:
            with contextlib.suppress(Exception):
                self._on_toggle_meeting()

    def _meeting_start_title(self) -> str:
        """The idle label, naming what a start would actually capture. With the
        mic switch off, "(audio + mic)" is simply false — and a menu that lies
        about the setting you just changed is worse than no label at all
        (report, 18.08.2026)."""
        key = "tray.meetingStart" if self._meeting_capture_mic else "tray.meetingStartSys"
        return self._t(key)

    def set_meeting_capture_mic(self, on: bool) -> None:
        """Called on launch and whenever the settings switch flips."""
        self._meeting_capture_mic = bool(on)

        def _do() -> None:
            with contextlib.suppress(Exception):
                # Only the idle label depends on it; while a capture runs (or drains)
                # the item says Stop/Stopping and must not be overwritten.
                if self._meeting_item is not None and self._meeting_item.state == 0:
                    self._meeting_item.title = self._meeting_start_title()
            self._push_popover()

        AppHelper.callAfter(_do)

    def set_levels_provider(self, fn) -> None:
        """``fn() -> {"sys": 0..1, "mic": 0..1} | None`` for the tray snapshot."""
        self._levels_provider = fn

    def _meeting_levels_for_tray(self):
        fn = getattr(self, "_levels_provider", None)
        if fn is None:
            return None
        try:
            return fn()
        except Exception:
            return None

    def set_meeting_active(self, active: bool) -> None:
        """Reflect capture on/off in the menu — checkmark + Start/Stop label.

        Hops to the main thread like every other AppKit mutation here. It used to
        write the NSMenuItem straight from the caller's thread, and _stop_meeting
        runs on a background thread: the write was silently dropped and the item
        kept reading "⏳ Stopping…" while everything main-thread-marshalled around
        it (title, status, HUD) had already gone back to idle. Reported 26.08.2026
        with a screenshot showing exactly that split."""

        def _do() -> None:
            self._meeting_mode = "active" if active else "idle"
            self._meeting_since = time.time() if active else None
            with contextlib.suppress(Exception):
                self._meeting_item.state = 1 if active else 0
                self._meeting_item.title = (
                    self._t("tray.meetingStop") if active else self._meeting_start_title()
                )
            self._push_popover()

        AppHelper.callAfter(_do)

    def set_meeting_stopping(self) -> None:
        """Third menu state, shown while a stop drains the queue (up to a minute).
        Without it the item kept saying "Stop transcribing" for the whole drain and
        clicking it did nothing visible — a frozen button, from the user's side.

        Main-thread hop for the same reason as set_meeting_active: enqueued in
        order, so a stop that immediately follows still lands after this one."""

        def _do() -> None:
            self._meeting_mode = "stopping"
            with contextlib.suppress(Exception):
                self._meeting_item.state = -1  # mixed: neither on nor off
                self._meeting_item.title = self._t("tray.meetingStopping")
            self._push_popover()

        AppHelper.callAfter(_do)

    # ── Settings window ───────────────────────────────────────────────────────
    def _open_settings_to_profiles(self, _sender) -> None:
        """'Edit in Settings…' from the profile submenu — jump straight to the
        Profiles screen instead of landing wherever the window was last left."""
        self._open_settings(_sender, screen="profiles")

    def open_history(self, path: str | None = None) -> None:
        """«Відкрити текст» з острова: Історія Писаря, картка цього транскрипту.
        Якщо вікно ще без show_history — просто Історія (без мініредактора)."""
        self._open_settings(None, screen="hist")
        win = self._settings_window
        fn = getattr(win, "show_history", None) if win is not None else None
        if fn is not None and path:
            try:
                fn(path)
            except Exception as e:
                print(f"⚠️ show_history failed: {e}")

    def _open_settings(self, _sender, screen: str | None = None) -> None:
        """Open the WKWebView settings panel (built lazily on first use)."""
        self._enhance_status_cache = None  # re-probe Ollama once, for this open
        self._diar_status_cache = None  # ...і так само перепитати стан діаризації
        try:
            if self._settings_window is None:
                from .settings_window import SettingsWindow

                self._settings_window = SettingsWindow(
                    state_provider=self._settings_state,
                    handlers={
                        "set_mic": self._set_mic,
                        "set_keep": self._set_keep,
                        "set_save": self._set_save,
                        "set_dataset": self._set_dataset,
                        "open_dataset_folder": self._open_dataset_folder,
                        "set_login": self._set_login,
                        "open_folder": self._open_recordings_folder,
                        "toggle_profile": self._win_toggle_profile,
                        "save_profile": self._win_save_profile,
                        "delete_profile": self._win_delete_profile,
                        "import_profiles": self._win_import_profiles,
                        "copy_ai_prompt": self._win_copy_ai_prompt,
                        "set_theme": self._set_theme,
                        "set_lang": self._set_lang,
                        "set_dictation_mode": self._set_dictation_mode,
                        "set_sound_cues": self._set_sound_cues,
                        "set_sound_cues_volume": self._set_sound_cues_volume,
                        "set_sound_cues_meeting": self._set_sound_cues_meeting,
                        "set_whisper_mode": self._set_whisper_mode,
                        "capture_hotkey": self._capture_hotkey,
                        "clear_hotkey": self._clear_hotkey,
                        "save_set": self._win_save_set,
                        "delete_set": self._win_delete_set,
                        "activate_set": self._win_activate_set,
                        "set_meeting_mic": self._set_meeting_mic,
                        "set_meeting_save": self._set_meeting_save,
                        "set_meeting_keep": self._set_meeting_keep,
                        **({"hist_set_last": self._on_hist_set_last} if self._on_hist_set_last else {}),
                        "set_meeting_on_top": self._set_meeting_on_top,
                        "set_meeting_lang": self._set_meeting_lang,
                        "set_meeting_prompt": self._set_meeting_prompt,
                        "set_meeting_prompt_source": self._set_meeting_prompt_source,
                        "set_meeting_source_mode": self._set_meeting_source_mode,
                        "set_meeting_diarize": self._set_meeting_diarize,
                        "set_ft_diarize": self._set_ft_diarize,
                        "set_diar_speakers": self._set_diar_speakers,
                        "set_thermal_mode": self._set_thermal_mode,
                        "set_diar_mic": self._set_diar_mic,
                        "set_thermal_meeting": self._set_thermal_meeting,
                        "set_thermal_ft": self._set_thermal_ft,
                        "diar_install": self._diar_install,
                        "set_meeting_hidden": self._set_meeting_hidden,
                        "set_meeting_opacity": self._set_meeting_opacity,
                        "open_transcripts_folder": self._open_transcripts_folder,
                        "choose_transcripts_folder": self._choose_transcripts_folder,
                        "reset_transcripts_folder": self._reset_transcripts_folder,
                        "open_meetings_folder": self._open_meetings_folder,
                        "ft_pick_files": self._ft_pick_files,
                        "set_ft_lang": self._set_ft_lang,
                        "set_ft_prompt": self._set_ft_prompt,
                        "set_ft_prompt_source": self._set_ft_prompt_source,
                        "save_prompt": self._save_saved_prompt,
                        "delete_prompt": self._delete_saved_prompt,
                        "ft_pause": self._ft_pause_toggle,
                        "ft_cancel_all": self._ft_cancel_all,
                        "ft_remove": self._ft_remove,
                        "ft_open_result": self._ft_open_result,
                        "set_enhance_enabled": self._set_enhance_enabled,
                        "set_enhance_model": self._set_enhance_model,
                        "set_enhance_style": self._set_enhance_style,
                    },
                )
            self._settings_window.show(screen)
        except Exception as e:
            rumps.notification("Pysar", self._t("notif.cantOpenSettings"), str(e)[:120])

    def _settings_state(self) -> dict:
        """Fresh snapshot for the settings window each time it opens."""
        return {
            "mics": self._mics,
            "current_mic": self._current_mic,
            "save_recordings": self._save_recordings,
            "tts_dataset": self._tts_dataset,
            "dataset_dir": self._dataset_dir or "",
            "dataset_stats": self._dataset_stats(),
            "keep_last": self._keep_last,
            "keep_last_options": list(self._keep_last_options),
            "launch_at_login": self._launch_at_login,
            "ui_theme": self._ui_theme,
            "ui_lang": self._ui_lang,
            "dictation_mode": self._dictation_mode,
            "sound_cues": self._sound_cues,
            "sound_cues_volume": self._sound_cues_volume,
            "sound_cues_meeting": self._sound_cues_meeting,
            "whisper_mode": self._whisper_mode,
            "t": strings(self._ui_lang),
            "hotkey": dict(self._hotkey),
            "hotkey_label": binding_label(self._hotkey["keycode"], self._hotkey["mods"]),
            "lang_hotkeys": self._lang_hotkeys_state(),
            "recordings_dir": self._recordings_dir or "",
            # Profile editor: the full library + the toggled-on group per language,
            # plus the token budget so the meter can update live in the window.
            "profiles": [dict(p) for p in self._profiles],
            "active_profiles": {lng: sorted(v) for lng, v in self._active_by_lang.items()},
            "current_lang": self._lang(),
            "token_budget": PROMPT_TOKEN_BUDGET,
            # Profile sets: each with its fixed ⌃⌥<digit> shortcut label by index,
            # plus whether it's the currently-live selection (explicit "active"
            # indicator — cleared once the user hand-edits a toggle).
            "profile_sets": self._profile_sets_state(),
            "max_sets": MAX_PROFILE_SETS,
            # Transcribe-everything (meeting) screen: current values + the language
            # options (same list as the dictation menu) and the transcripts folder.
            "meeting_capture_mic": self._meeting_capture_mic,
            "meeting_save_file": self._meeting_save_file,
            "meeting_on_top": self._meeting_on_top,
            "meeting_mode": self._meeting_mode,
            "meeting_prompt": self._meeting_prompt,
            "meeting_prompt_source": self._meeting_prompt_source,
            "meeting_source_mode": self._meeting_source_mode,
            "meeting_diarize": self._meeting_diarize,
            "ft_diarize": self._ft_diarize,
            "diar_speakers": self._diar_speakers,
            "thermal_mode": self._thermal_mode,
            "diar_mic": self._diar_mic,
            "thermal_meeting": self._thermal_meeting,
            "thermal_ft": self._thermal_ft,
            "diar_status": self._diar_status(),
            "diar_busy": self._diar_busy,
            "diar_progress": self._diar_progress,
            "meeting_hidden": self._meeting_hidden,
            "meeting_island_opacity": self._meeting_island_opacity,
            "meeting_keep_last": self._meeting_keep_last,
            "meeting_keep_options": list(self._meeting_keep_options),
            "meeting_modes": [{"value": code, "label": label} for code, label in self._modes],
            # Audio (WAV) folder — separate from transcripts_dir below: that one
            # holds the Markdown transcript, this is the mic/system-audio buffer
            # the "Keep meeting recordings" rotation prunes.
            "meetings_dir": self._meetings_dir or "",
            "transcripts_dir": self._transcripts_dir(),
            "transcripts_dir_custom": self._transcripts_dir_is_custom(),
            # File transcription: current queue snapshot for the drill-in screen.
            "ft_lang": self._ft_lang or self._lang(),
            "ft_prompt": self._ft_prompt,
            "ft_prompt_source": self._ft_prompt_source,
            "saved_prompts": [dict(p) for p in self._saved_prompts],
            "ft_queue": (
                self._ft_queue.snapshot()
                if self._ft_queue is not None
                else {"state": "idle", "items": [], "done_count": 0, "total": 0}
            ),
            "ft_ffmpeg_ok": self._ft_ffmpeg_ok(),
            # Enhance — post-dictation LLM styling (Ollama probe runs on open only).
            "enhance_enabled": self._enhance_enabled,
            "enhance_model": self._enhance_model,
            "enhance_style": self._enhance_style,
            "enhance_styles": [
                {"key": p["key"], "name_uk": p["name_uk"], "name_en": p["name_en"]}
                for p in STYLE_PRESETS
            ],
            "enhance_status": self._enhance_status(),
        }

    def _enhance_status(self) -> dict:
        """Cached Ollama probe. Invalidated when the settings window opens, so
        the Enhance screen still shows a fresh answer, while progress pushes
        reuse it instead of hitting the network on the main thread every second
        (list_models() alone has a 5 s timeout — that would freeze the UI)."""
        if self._enhance_status_cache is None:
            self._enhance_status_cache = (
                self._enhance_status_provider()
                if self._enhance_status_provider
                else {"alive": False, "models": []}
            )
        return self._enhance_status_cache

    @staticmethod
    def _transcripts_dir() -> str:
        from ..transcripts import transcripts_dir

        with contextlib.suppress(Exception):
            return str(transcripts_dir())
        return ""

    @staticmethod
    def _transcripts_dir_is_custom() -> bool:
        """True when the live folder is not the built-in one — the UI shows a
        "use the default" reset only then. Compared by resolved path so a chosen
        folder that happens to BE the default doesn't read as custom."""
        from ..transcripts import default_transcripts_dir, transcripts_dir

        with contextlib.suppress(Exception):
            return transcripts_dir().resolve() != default_transcripts_dir().resolve()
        return False

    def _profile_sets_state(self) -> list[dict]:
        active = {lng: list(v) for lng, v in self._active_by_lang.items()}
        live = active_set_index(self._profile_sets, self._profiles, active)
        return [
            {
                "name": s["name"],
                "members": list(s.get("members", [])),
                "label": set_hotkey_label(i, s),
                "assigned": s.get("keycode") is not None,  # True = custom override
                "active": i == live,
            }
            for i, s in enumerate(self._profile_sets)
        ]

    # Settings handlers — invoked on the main thread from the JS bridge.
    def _set_mic(self, name: str | None) -> None:
        self._current_mic = name
        if self._on_select_mic:
            self._on_select_mic(name)

    def _set_keep(self, n: int) -> None:
        self._keep_last = int(n)
        if self._on_set_keep_last:
            self._on_set_keep_last(int(n))

    def _set_save(self, enabled: bool) -> None:
        self._save_recordings = bool(enabled)
        if self._on_toggle_save:
            self._on_toggle_save(bool(enabled))

    def _set_dataset(self, enabled: bool) -> None:
        self._tts_dataset = bool(enabled)
        if self._on_toggle_dataset:
            self._on_toggle_dataset(bool(enabled))

    def _dataset_stats(self) -> dict:
        """Corpus size for the Settings screen — collecting for a voice model is a
        long game, and a toggle with no visible progress is a toggle you forget."""
        try:
            from ..recordings import dataset_stats

            clips, hours = dataset_stats()
            return {"clips": clips, "hours": round(hours, 2)}
        except Exception:
            return {"clips": 0, "hours": 0.0}

    def _set_login(self, enabled: bool) -> None:
        ok = set_login_item(bool(enabled))
        self._launch_at_login = bool(enabled) and ok
        if self._on_toggle_login:
            self._on_toggle_login(self._launch_at_login)
        if enabled and ok and login_item_status() == "requires_approval":
            # Unsigned app: registered but macOS needs a confirm; we already opened
            # the Login Items pane — tell the user what to click.
            rumps.notification(
                "Pysar",
                self._t("notif.loginApprove"),
                self._t("notif.loginApproveBody"),
            )
        elif enabled and not ok:
            rumps.notification(
                "Pysar",
                self._t("notif.cantLogin"),
                self._t("notif.cantLoginBody"),
            )

    def _set_sound_cues(self, on: bool) -> None:
        self._sound_cues = bool(on)
        if self._on_set_sound_cues:
            self._on_set_sound_cues(self._sound_cues)

    def _set_sound_cues_meeting(self, on: bool) -> None:
        self._sound_cues_meeting = bool(on)
        if self._on_set_sound_cues_meeting:
            self._on_set_sound_cues_meeting(self._sound_cues_meeting)

    def _set_whisper_mode(self, on: bool) -> None:
        self._whisper_mode = bool(on)
        if self._on_set_whisper_mode:
            self._on_set_whisper_mode(self._whisper_mode)

    def _set_sound_cues_volume(self, vol: str) -> None:
        self._sound_cues_volume = vol if vol in ("quiet", "normal") else "normal"
        if self._on_set_sound_cues_volume:
            self._on_set_sound_cues_volume(self._sound_cues_volume)

    def _set_dictation_mode(self, mode: str) -> None:
        self._dictation_mode = mode if mode in ("batch", "streaming") else "batch"
        if self._on_set_dictation_mode:
            self._on_set_dictation_mode(self._dictation_mode)

    def _set_theme(self, theme: str) -> None:
        self._ui_theme = theme if theme in ("auto", "light", "dark") else "auto"
        self._push_popover()
        if self._on_set_theme:
            self._on_set_theme(self._ui_theme)
        if self._settings_window is not None:
            with contextlib.suppress(Exception):
                self._settings_window.apply_theme(self._ui_theme)

    def _open_recordings_folder(self) -> None:
        if self._recordings_dir:
            subprocess.run(["open", self._recordings_dir], check=False)

    def _open_dataset_folder(self) -> None:
        if self._dataset_dir:
            subprocess.run(["open", self._dataset_dir], check=False)

    def _open_meetings_folder(self) -> None:
        """Reveal the meeting AUDIO folder (WAV recordings) — distinct from
        _open_transcripts_folder, which opens the Markdown transcript folder.
        The folder is created on demand so the button can never fail just
        because no meeting has been recorded yet."""
        if not self._meetings_dir:
            return
        from pathlib import Path

        with contextlib.suppress(Exception):
            Path(self._meetings_dir).mkdir(parents=True, exist_ok=True)
        subprocess.run(["open", self._meetings_dir], check=False)

    # Enhance handlers — same mirror+callback shape as the meeting ones ─────────
    def _set_enhance_enabled(self, on: bool) -> None:
        self._enhance_enabled = bool(on)
        if self._on_set_enhance_enabled:
            self._on_set_enhance_enabled(self._enhance_enabled)

    def _set_enhance_model(self, model: str) -> None:
        self._enhance_model = (model or "").strip()
        if self._on_set_enhance_model:
            self._on_set_enhance_model(self._enhance_model)

    def _set_enhance_style(self, style: str) -> None:
        self._enhance_style = style
        if self._on_set_enhance_style:
            self._on_set_enhance_style(style)

    # Transcribe-everything (meeting) handlers — same mirror+callback shape ─────
    def _set_meeting_mic(self, on: bool) -> None:
        # set_meeting_capture_mic also re-labels the menu item, so the switch and
        # the menu can never disagree about what a recording will contain.
        self.set_meeting_capture_mic(on)
        if self._on_set_meeting_mic:
            self._on_set_meeting_mic(self._meeting_capture_mic)

    def _set_meeting_save(self, on: bool) -> None:
        self._meeting_save_file = bool(on)
        if self._on_set_meeting_save:
            self._on_set_meeting_save(self._meeting_save_file)

    def _set_meeting_keep(self, n: int) -> None:
        self._meeting_keep_last = int(n)
        if self._on_set_meeting_keep:
            self._on_set_meeting_keep(int(n))

    def _set_meeting_on_top(self, on: bool) -> None:
        self._meeting_on_top = bool(on)
        if self._on_set_meeting_on_top:
            self._on_set_meeting_on_top(self._meeting_on_top)

    def _set_meeting_lang(self, mode: str | None) -> None:
        valid = {code for code, _ in self._modes}
        self._meeting_mode = mode if mode in valid else None
        if self._on_set_meeting_lang:
            self._on_set_meeting_lang(self._meeting_mode)

    def _set_meeting_prompt(self, text: str) -> None:
        self._meeting_prompt = (text or "").strip()
        if self._on_set_meeting_prompt:
            self._on_set_meeting_prompt(self._meeting_prompt)

    def _set_meeting_prompt_source(self, source: str) -> None:
        self._meeting_prompt_source = source if source in ("custom", "profiles") else "custom"
        if self._on_set_meeting_prompt_source:
            self._on_set_meeting_prompt_source(self._meeting_prompt_source)

    def _diar_status(self) -> dict:
        """Кешований знімок готовності діаризації (імпорт рушія недешевий, а
        state_provider смикається на кожен push)."""
        if self._diar_status_cache is None:
            self._diar_status_cache = (
                self._diar_status_provider()
                if self._diar_status_provider
                else {"engine": False, "models": False, "ready": False}
            )
        return self._diar_status_cache

    def _set_meeting_diarize(self, on) -> None:
        self._meeting_diarize = bool(on)
        if self._on_set_meeting_diarize:
            self._on_set_meeting_diarize(self._meeting_diarize)

    def _set_ft_diarize(self, on) -> None:
        self._ft_diarize = bool(on)
        if self._on_set_ft_diarize:
            self._on_set_ft_diarize(self._ft_diarize)

    def _set_thermal_mode(self, mode) -> None:
        self._thermal_mode = str(mode or "normal")
        if self._on_set_thermal_mode:
            self._on_set_thermal_mode(self._thermal_mode)

    def _set_diar_mic(self, on) -> None:
        self._diar_mic = bool(on)
        if self._on_set_diar_mic:
            self._on_set_diar_mic(self._diar_mic)

    def _set_thermal_meeting(self, on) -> None:
        self._thermal_meeting = bool(on)
        if self._on_set_thermal_meeting:
            self._on_set_thermal_meeting(self._thermal_meeting)

    def _set_thermal_ft(self, on) -> None:
        self._thermal_ft = bool(on)
        if self._on_set_thermal_ft:
            self._on_set_thermal_ft(self._thermal_ft)

    def _set_diar_speakers(self, count) -> None:
        try:
            n = int(count)
        except Exception:
            n = 0
        self._diar_speakers = n if 2 <= n <= 12 else 0
        if self._on_set_diar_speakers:
            self._on_set_diar_speakers(self._diar_speakers)

    def _diar_install(self, _=None) -> None:
        """Докачка рушія й моделей. Обовʼязково у фоні: pip + ~110 МБ — це
        хвилини, а вікно налаштувань живе на головному потоці й замерзло б."""
        if self._diar_busy or self._on_diar_install is None:
            return
        self._diar_busy = True
        self._diar_progress = self._t("diar.starting")
        self._refresh_settings_window()
        threading.Thread(target=self._diar_install_worker, daemon=True).start()

    def _diar_install_worker(self) -> None:
        def progress(msg: str) -> None:
            self._diar_progress = msg
            AppHelper.callAfter(self._refresh_settings_window)

        try:
            ok, msg = self._on_diar_install(progress)
        except Exception as e:  # ніколи не лишати кнопку в стані «качаю» назавжди
            ok, msg = False, str(e)[:160]
        self._diar_busy = False
        self._diar_progress = msg
        self._diar_status_cache = None  # перепитати: файли щойно зʼявились
        AppHelper.callAfter(self._refresh_settings_window)
        if ok:
            AppHelper.callAfter(
                rumps.notification, "Pysar", self._t("diar.readyTitle"), self._t("diar.readyMsg")
            )

    def _set_meeting_source_mode(self, mode: str) -> None:
        self._meeting_source_mode = mode if mode in ("off", "fast", "smart") else "off"
        if self._on_set_meeting_source_mode:
            self._on_set_meeting_source_mode(self._meeting_source_mode)

    def _set_meeting_hidden(self, on: bool) -> None:
        self._meeting_hidden = bool(on)
        if self._on_set_meeting_hidden:
            self._on_set_meeting_hidden(self._meeting_hidden)

    def _set_meeting_opacity(self, value: float) -> None:
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        self._meeting_island_opacity = max(0.0, min(1.0, v))
        if self._on_set_meeting_opacity:
            self._on_set_meeting_opacity(self._meeting_island_opacity)

    def _open_transcripts_folder(self) -> None:
        path = self._transcripts_dir()
        if path:
            subprocess.run(["open", path], check=False)

    def _choose_transcripts_folder(self) -> None:
        """Folder picker for transcript output — shared by "transcribe
        everything" and file transcription, which write to the same place.
        Runs on the main thread (JS bridge messages arrive there)."""
        try:
            from AppKit import NSOpenPanel

            panel = NSOpenPanel.openPanel()
            panel.setCanChooseFiles_(False)
            panel.setCanChooseDirectories_(True)
            panel.setCanCreateDirectories_(True)
            panel.setAllowsMultipleSelection_(False)
            if panel.runModal() != 1:  # NSModalResponseOK
                return
            urls = panel.URLs()
            path = str(urls[0].path()) if urls else ""
        except Exception as e:
            rumps.notification("Pysar", "Transcripts folder", str(e)[:120])
            return
        if not path:
            return
        self._apply_transcripts_dir(path)

    def _reset_transcripts_folder(self) -> None:
        self._apply_transcripts_dir("")

    def _apply_transcripts_dir(self, path: str) -> None:
        from ..transcripts import set_transcripts_dir

        set_transcripts_dir(path or None)
        if self._on_set_transcripts_dir:
            self._on_set_transcripts_dir(path)
        self._refresh_settings_window()

    # ── File transcription (Settings → "Transcribe a file") ──────────────────

    @staticmethod
    def _ft_ffmpeg_ok() -> bool:
        from ..file_transcriber import ffmpeg_path, ffprobe_path

        return ffmpeg_path() is not None and ffprobe_path() is not None

    def _set_ft_lang(self, mode: str) -> None:
        valid = {code for code, _ in self._modes}
        if mode in valid:
            self._ft_lang = mode

    def _set_ft_prompt(self, text: str) -> None:
        self._ft_prompt = (text or "").strip()
        if self._on_set_ft_prompt:
            self._on_set_ft_prompt(self._ft_prompt)

    def _set_ft_prompt_source(self, source: str) -> None:
        self._ft_prompt_source = source if source in ("auto", "custom") else "auto"
        if self._on_set_ft_prompt_source:
            self._on_set_ft_prompt_source(self._ft_prompt_source)

    def _save_saved_prompt(self, payload) -> None:
        # payload = {"name": …, "text": …} from the settings webview.
        if not isinstance(payload, dict):
            return
        name = str(payload.get("name") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not name or not text:
            return
        self._saved_prompts = [p for p in self._saved_prompts if p.get("name") != name]
        self._saved_prompts.append({"name": name, "text": text})
        if self._on_save_saved_prompt:
            self._on_save_saved_prompt(name, text)

    def _delete_saved_prompt(self, name) -> None:
        name = str(name or "").strip()
        if not name:
            return
        self._saved_prompts = [p for p in self._saved_prompts if p.get("name") != name]
        if self._on_delete_saved_prompt:
            self._on_delete_saved_prompt(name)

    def _ft_resolve_prompt(self) -> str:
        """Whisper context for the file job — mirrors the meeting resolver:
        a non-empty custom hint wins; otherwise the active speech profiles of
        the file's language (or the neutral language seed)."""
        if self._ft_prompt_source == "custom" and self._ft_prompt.strip():
            return self._ft_prompt.strip()
        mode = MODES.get(self._ft_lang or self._current)
        lang = mode["language"] if mode else ""
        active = sorted(self._active_by_lang.get(lang, set()))
        return compose_prompt(self._profiles, active, lang) or LANG_SEED.get(lang, "")

    def _ft_queue_active(self) -> bool:
        if self._ft_queue is None:
            return False
        return self._ft_queue.snapshot()["state"] in ("scanning", "running", "pausing", "paused")

    def _ft_pick_files(self) -> None:
        """NSOpenPanel (multi-select, folders allowed) → start a background
        FileTranscriptionQueue, or append to the existing one. Runs on the main
        thread (JS bridge messages arrive there), so the panel is safe.

        Appending is the point: picking files no longer has to be a single
        up-front decision, so a file can be added while the queue is chewing
        through the previous one."""
        # The UI disables the button in this state; the guard covers a stale page.
        if self._ft_prompt_source == "custom" and not self._ft_prompt.strip():
            return
        try:
            from AppKit import NSOpenPanel

            panel = NSOpenPanel.openPanel()
            panel.setCanChooseDirectories_(True)
            panel.setAllowsMultipleSelection_(True)
            with contextlib.suppress(Exception):
                from UniformTypeIdentifiers import UTType

                # Folders must stay selectable alongside media files.
                panel.setAllowedContentTypes_(
                    [
                        UTType.typeWithIdentifier_("public.audiovisual-content"),
                        UTType.typeWithIdentifier_("public.folder"),
                    ]
                )
            if panel.runModal() != 1:  # NSModalResponseOK
                return
            paths = [str(url.path()) for url in panel.URLs()]
        except Exception as e:
            rumps.notification("Pysar", "File transcription", str(e)[:120])
            return
        if not paths:
            return

        from ..file_transcriber import FileTranscriptionQueue

        if self._ft_queue is not None and self._ft_queue_active():
            # Language and context hint stay those of the run in progress —
            # changing them mid-queue would silently reinterpret the files
            # already waiting in it. A finished queue is replaced instead, so a
            # language switched between runs takes effect.
            self._ft_queue.add(paths)
        else:
            self._ft_last_state = "idle"
            self._ft_queue = FileTranscriptionQueue(
                paths,
                self._ft_lang or self._lang(),
                prompt=self._ft_resolve_prompt(),
                on_change=self._ft_on_change,
                diarize=self._ft_diarize,
                speakers=self._diar_speakers,
            )
            self._ft_queue.start()
        self._refresh_settings_window()

    def _ft_on_change(self, snap: dict) -> None:
        """Queue callback — arrives on worker threads. Progress ticks are
        throttled to 1 Hz; any queue-state transition pushes immediately (a
        missed final push would freeze the UI on a stale 'running')."""
        state = snap["state"]
        now = time.monotonic()
        state_changed = state != self._ft_last_state
        if not state_changed and now - self._ft_last_push < 1.0:
            return
        self._ft_last_push = now
        if state_changed:
            self._ft_last_state = state
            if state in ("done", "cancelled"):
                AppHelper.callAfter(
                    rumps.notification,
                    "Pysar",
                    self._t("ft.notif.done" if state == "done" else "ft.notif.cancelled"),
                    f"{snap['done_count']}/{snap['total']}",
                )
        AppHelper.callAfter(self._refresh_settings_window)

    def _ft_pause_toggle(self) -> None:
        if self._ft_queue is None:
            return
        if self._ft_queue.snapshot()["state"] in ("pausing", "paused"):
            self._ft_queue.resume()
        else:
            self._ft_queue.pause()

    def _ft_cancel_all(self) -> None:
        if self._ft_queue is not None:
            self._ft_queue.cancel_all()

    def _ft_remove(self, item_id) -> None:
        if self._ft_queue is not None:
            with contextlib.suppress(TypeError, ValueError):
                self._ft_queue.remove(int(item_id))

    def _ft_open_result(self, item_id) -> None:
        if self._ft_queue is None:
            return
        snap = self._ft_queue.snapshot()
        try:
            wanted = int(item_id)
        except (TypeError, ValueError):
            return
        for item in snap["items"]:
            if item["id"] == wanted and item["result_path"]:
                subprocess.run(["open", "-R", item["result_path"]], check=False)
                return

    # Profile editor handlers (from the Settings window's JS bridge) ───────────
    def _win_toggle_profile(self, value: dict) -> None:
        """A profile's on/off switch flipped in the window. Persist via the app
        callback and mirror it into the menu's checkmarks — no window reload, the
        page updates its own meter live.

        The window sends its language explicitly (the row already knows it —
        the profile list is rendered grouped by language) rather than us
        re-deriving it by name, which would be ambiguous once the same name
        can exist under more than one language."""
        name, active = value.get("name", ""), bool(value.get("active"))
        lang = value.get("language") or "uk"
        group = self._active_by_lang.setdefault(lang, set())
        if active:
            group.add(name)
        else:
            group.discard(name)
        if self._on_toggle_profile:
            self._on_toggle_profile(name, lang, active)
        AppHelper.callAfter(self._populate_profiles_menu, True)

    def _win_save_profile(self, value: dict) -> None:
        """Add or edit a profile. On a name clash/blank the app callback returns
        an error → notify and leave the window as-is; on success refresh both the
        menu and the window (so the list, meter and any rename are reflected)."""
        if not self._on_save_profile:
            return
        original = value.get("original") or None
        original_lang = value.get("originalLanguage") or None
        extra = [value["enhance"]] if value.get("enhance") is not None else []
        updated, err = self._on_save_profile(
            value.get("name", ""),
            value.get("language", "uk"),
            value.get("prompt", ""),
            original,
            original_lang,
            *extra,
        )
        if err:
            rumps.notification("Pysar", self._t("notif.cantSaveProfile"), err)
            return
        self._profiles = updated
        AppHelper.callAfter(self._populate_profiles_menu, True)
        self._refresh_settings_window(self._t("notice.saved"))

    def _win_delete_profile(self, value: dict) -> None:
        if not self._on_delete_profile:
            return
        name, lang = value.get("name", ""), value.get("language") or "uk"
        self._profiles = self._on_delete_profile(name, lang)
        group = self._active_by_lang.get(lang)
        if group is not None:
            group.discard(name)
        AppHelper.callAfter(self._populate_profiles_menu, True)
        self._refresh_settings_window(self._t("notice.deleted", name=name))

    def _win_import_profiles(self, payload: str | dict) -> None:
        """JSON pasted into the window's import panel: merge, sync menu, report.

        `payload` is `{"text": str, "force": bool}` from the JS side (a bare
        string is also accepted for older callers). `force` is only true on the
        resend after the user confirmed an overwrite the backend flagged."""
        if not self._on_import_profiles:
            return
        if isinstance(payload, dict):
            text, force = payload.get("text", ""), bool(payload.get("force"))
        else:
            text, force = payload, False
        updated, count, err, conflicts = self._on_import_profiles(text, force)
        if err:
            self._refresh_settings_window(self._t("notice.importFail", err=err))
            return
        if conflicts:
            # Nothing was saved — surface the conflict so the user explicitly
            # confirms before anything of theirs gets overwritten.
            self._refresh_settings_window(
                extra={"import_conflict": {"text": text, "names": conflicts}}
            )
            return
        self._profiles = updated
        AppHelper.callAfter(self._populate_profiles_menu, True)
        self._refresh_settings_window(
            self._t("notice.imported", count=count), extra={"import_done": True}
        )

    def _win_copy_ai_prompt(self, lang: str | None = None) -> None:
        # Copy the prompt in the picked language (sent with the action, so it works
        # even if the set_lang message hasn't been processed yet).
        use = lang if lang in ("uk", "en") else self._ui_lang
        subprocess.run(["pbcopy"], input=meta_prompt(use).encode("utf-8"), check=False)

    def _set_lang(self, lang: str) -> None:
        self._ui_lang = lang if lang in ("uk", "en") else "uk"
        if self._on_set_lang:
            self._on_set_lang(self._ui_lang)
        # Re-localize every live surface: the hint line, the static menu titles
        # (previously frozen at launch language — see history), the meeting
        # start/stop item (kept in sync with its current on/off state), the
        # quit button, and the open Settings window.
        self._hint.title = self._t(
            "tray.hotkey", label=binding_label(self._hotkey["keycode"], self._hotkey["mods"])
        )
        self._lang_submenu.title = self._t("tray.languages")
        self._profiles_submenu.title = self._t("tray.profiles")
        self._settings_item.title = self._t("tray.settings")
        self._meeting_item.title = (
            self._t("tray.meetingStop") if self._meeting_item.state else self._meeting_start_title()
        )
        with contextlib.suppress(Exception):
            if self._app.quit_button is not None:
                self._app.quit_button.title = self._t("tray.quit")
        self._push_popover()
        self._refresh_settings_window()

    def _capture_hotkey(self, slot: str) -> None:
        """Begin live key-capture for a hotkey slot ("__toggle__" or a language
        code). The rebind + persist happens in the app callback once a key lands;
        bindings apply immediately (no relaunch)."""
        if self._on_capture_hotkey:
            self._on_capture_hotkey(slot)

    def _clear_hotkey(self, action: str) -> None:
        """Unassign a language slot's shortcut (back to no hotkey)."""
        if self._on_clear_hotkey:
            self._on_clear_hotkey(action)

    # Profile-set handlers (from the Settings window's JS bridge) ───────────────
    def _win_save_set(self, value: dict) -> None:
        """Create/replace a profile set from the window editor. On error notify
        and leave the window; on success store and re-render so the new ⌃⌥<digit>
        badge and member summary show at once."""
        if not self._on_save_set:
            return
        idx = value.get("index")
        idx = int(idx) if isinstance(idx, int) else None
        sets, err = self._on_save_set(idx, value.get("name", ""), value.get("members") or [])
        if err:
            self._refresh_settings_window(err)
            return
        self._profile_sets = sets
        self._refresh_settings_window(self._t("notice.saved"))

    def _win_delete_set(self, index: int) -> None:
        if not self._on_delete_set:
            return
        self._profile_sets = self._on_delete_set(int(index))
        self._refresh_settings_window()

    def _win_activate_set(self, index: int) -> None:
        if self._on_activate_set:
            self._on_activate_set(int(index))

    def set_active_profiles(self, active_profiles: dict) -> None:
        """Mirror an externally-changed active selection (a set activated by its
        ⌃⌥<digit> hotkey, possibly off the listener thread) into the menu
        checkmarks and the open window. Marshalled to the main thread."""

        def _apply() -> None:
            self._active_by_lang = {lng: set(v) for lng, v in (active_profiles or {}).items()}
            self._populate_profiles_menu(True)
            self._refresh_settings_window()

        AppHelper.callAfter(_apply)

    def update_hotkeys(self, hotkey: dict, lang_hotkeys: list[dict]) -> None:
        """Reflect a freshly-captured binding set: update the menu hint and push
        new state into the open Settings window."""
        self._hotkey = hotkey
        self._lang_hotkeys = lang_hotkeys
        self._hint.title = self._t(
            "tray.hotkey", label=binding_label(hotkey["keycode"], hotkey["mods"])
        )
        self._push_popover()
        self._refresh_settings_window()

    def _lang_hotkeys_state(self) -> list[dict]:
        out = []
        for h in self._lang_hotkeys:
            assigned = h.get("keycode") is not None
            out.append(
                {
                    "action": h["action"],
                    "assigned": assigned,
                    "label": binding_label(h["keycode"], h.get("mods", [])) if assigned else "",
                    "lang_label": MODE_LABELS.get(h["action"], h["action"]),
                }
            )
        return out

    def _refresh_settings_window(
        self, notice: str | None = None, extra: dict | None = None
    ) -> None:
        """Push fresh state into the open window (after add/edit/delete/import)
        without a reload, so the user stays on the Profiles screen."""
        if self._settings_window is not None:
            with contextlib.suppress(Exception):
                self._settings_window.refresh(notice, extra)

    def _make_callback(self, code: str):
        def _cb(_sender):
            self.set_current_mode(code)
            self._on_mode_select(code)

        return _cb

    # ── Profiles ──────────────────────────────────────────────────────────────
    def _lang(self) -> str:
        """Whisper decode language of the active mode — profiles are filtered by it."""
        mode = MODES.get(self._current)
        return mode["language"] if mode else "uk"

    def _populate_profiles_menu(self, rebuild: bool = False) -> None:
        """Build (or rebuild, after an import) the Profiles submenu: a token-budget
        line, one multi-select toggle per profile, then import / copy-prompt.

        `rebuild=False` on first build (called from __init__ *before* the submenu
        is attached to the app menu — clearing then would hit removeAllItems on a
        nil NSMenu). `rebuild=True` after an import, when it's live and must be
        cleared before re-adding."""
        sub = self._profiles_submenu
        if rebuild:
            sub.clear()
        # Budget meter — info only (no callback → shown disabled).
        self._budget_item = rumps.MenuItem("")
        self._refresh_budget()
        sub.add(self._budget_item)
        sub.add(rumps.separator)

        # Show only the current language's profiles, with checkmarks for that
        # language's active group. Switching mode rebuilds this list.
        cur = self._lang()
        active = self._active_by_lang.get(cur, set())
        self._profile_items: dict[str, rumps.MenuItem] = {}
        shown = 0
        for p in self._profiles:
            if p.get("language", "") != cur:
                continue
            name = p.get("name", "")
            item = rumps.MenuItem(name, callback=self._make_profile_callback(name))
            item.state = 1 if name in active else 0
            self._profile_items[name] = item
            sub.add(item)
            shown += 1
        if shown == 0:
            sub.add(rumps.MenuItem(self._t("tray.noProfiles", lang=cur)))

        # Editing, import and the AI-prompt helper all live in Settings → Speech
        # profiles now; the menu keeps only the quick on/off toggles for the
        # language you're dictating in.
        sub.add(rumps.separator)
        sub.add(
            rumps.MenuItem(self._t("tray.editInSettings"), callback=self._open_settings_to_profiles)
        )
        self._push_popover()

    def _refresh_budget(self) -> None:
        lang = self._lang()
        active = list(self._active_by_lang.get(lang, set()))
        used, budget = budget_usage(self._profiles, active, lang)
        warn = self._t("tray.overBudget") if used > budget else ""
        self._budget_item.title = self._t(
            "tray.tokens", lang=lang, used=used, budget=budget, warn=warn
        )

    def _make_profile_callback(self, name: str):
        def _cb(_sender):
            item = self._profile_items[name]
            now_on = not bool(item.state)
            item.state = 1 if now_on else 0
            lang = self._lang()
            group = self._active_by_lang.setdefault(lang, set())
            if now_on:
                group.add(name)
            else:
                group.discard(name)
            self._refresh_budget()
            if self._on_toggle_profile:
                self._on_toggle_profile(name, lang, now_on)
            self._push_popover()

        return _cb

    def _refresh_checkmarks(self) -> None:
        for code, item in self._mode_items.items():
            item.state = 1 if code == self._current else 0
        self._push_popover()

    # NSStatusItem / NSMenuItem must be mutated on the main thread or AppKit
    # raises NSException → SIGABRT. Our callers (CGEventTap CFRunLoop, the
    # _finish daemon thread, the whisper health check) live on background
    # threads, so we hop to main via AppHelper.callAfter.

    def _apply_status_glyph(self, title: str) -> None:
        """Menu-bar glyph (04.12.2026): a language flag emoji becomes a mono
        template PNG (backend/flags_mono, 18 pt @1x/@2x, tinted by macOS for
        light/dark); every other title (recording, busy, warning...) stays an
        emoji and clears the image."""
        path = _mono_flag_path(title)
        self._title_raw = title
        if path is not None:
            try:
                # colored chip is not a template; mono fallback is
                self._app._template = "/flags_mono/" in path  # before icon: rumps tints at load time
                self._app.icon = path
                with contextlib.suppress(Exception):
                    self._app._icon_nsimage.setSize_((18.0, 18.0))  # rumps default is 20
                self._app.title = None
                return
            except Exception as e:  # fall back to the emoji, never break the tray
                print(f"⚠️ mono flag icon failed: {e}")
        # non-flag state: template PNG, never an emoji in the menu bar
        name = _status_icon_name(title)
        self._title_raw = title
        try:
            from pathlib import Path

            d = Path(__file__).resolve().parent / "status_icons"
            self._app._template = True
            self._app.icon = str(d / f"{name}.png")
            with contextlib.suppress(Exception):
                self._app._icon_nsimage.setSize_((18.0, 18.0))
            self._app.title = None
        except Exception as e:  # last resort: empty title, never an emoji
            print(f"⚠️ status icon failed: {e}")
            self._app.title = ""

    def set_title(self, title: str) -> None:
        def _do() -> None:
            self._apply_status_glyph(title)
            self._tstate = kind_from_legacy(title, str(self._status.title or ""), self._meeting_mode)
            self._push_popover()

        AppHelper.callAfter(_do)

    def set_status(self, text: str) -> None:
        def _do() -> None:
            self._status.title = strip_emoji(text)
            self._tstate = kind_from_legacy(getattr(self, "_title_raw", "") or str(self._app.title or ""), text, self._meeting_mode)
            self._push_popover()

        AppHelper.callAfter(_do)

    def _hud_obj(self):
        if self._hud is None:
            from ._hud import StatusHUD

            self._hud = StatusHUD()
            self._hud.set_action_handler(self._pill_action)
        return self._hud

    def _pill_action(self, action: str) -> None:
        if self._on_pill_action:
            with contextlib.suppress(Exception):
                self._on_pill_action(action)

    def show_hud(self, text: str, state: str = "listening", icon=None) -> None:
        """Legacy entry: show a status string in the pill. The pill is built lazily
        on the main thread; any AppKit failure is swallowed so a missing overlay
        never breaks dictation."""

        def _do() -> None:
            with contextlib.suppress(Exception):
                hud = self._hud_obj()
                hud.set_context(ui_lang=self._ui_lang)
                hud.show(strip_emoji(text), self._ui_theme, state, None, icon=icon)

        AppHelper.callAfter(_do)

    def show_pill(self, state, **ctx) -> None:
        """Show/update the dictation pill in an explicit PillState (see pill.py)."""

        def _do() -> None:
            with contextlib.suppress(Exception):
                self._tstate = state_from_pill(state, self._tstate, **ctx)
                self._sync_stop_item()
                self._push_popover()
            with contextlib.suppress(Exception):
                self._hud_obj().show_pill(state, self._ui_theme, self._ui_lang, **ctx)

        AppHelper.callAfter(_do)

    def set_state(self, kind, code: str = "", text: str = "") -> None:
        """Explicit tray state (tray_state.TrayKind) — for writers that know exactly
        what is going on (whisper down, mic error) instead of a status string."""

        def _do() -> None:
            k = TrayKind(kind)
            self._tstate = TrayState(k, code, text, time.time() if k is TrayKind.RECORDING else None)
            self._sync_stop_item()
            self._push_popover()

        AppHelper.callAfter(_do)

    def pill_level(self, level: float, elapsed: float) -> None:
        """~10 Hz while recording: bars + timer."""

        def _do() -> None:
            with contextlib.suppress(Exception):
                if self._hud is not None:
                    self._hud.push_level(level, elapsed, self._ui_lang, self._ui_theme)

        AppHelper.callAfter(_do)

    def arm_escape(self, callback) -> None:
        """Esc cancels the take — monitor exists only while a take is alive."""

        def _do() -> None:
            with contextlib.suppress(Exception):
                if self._esc is None:
                    from ._hud import EscMonitor

                    self._esc = EscMonitor()
                self._esc.arm(callback)

        AppHelper.callAfter(_do)

    def disarm_escape(self) -> None:
        def _do() -> None:
            with contextlib.suppress(Exception):
                if self._esc is not None:
                    self._esc.disarm()

        AppHelper.callAfter(_do)

    def open_mic_settings(self) -> None:
        """"Choose microphone" button on the silent-mic pill."""
        AppHelper.callAfter(self._open_settings, None)

    def _status_item_frame(self):
        """Screen frame (x, y, w, h) of our status-bar button, so the HUD can
        anchor under the icon. None if it can't be read (HUD falls back to the
        top-right corner)."""
        with contextlib.suppress(Exception):
            button = self._app._nsapp.nsstatusitem.button()
            f = button.window().frame()
            return (f.origin.x, f.origin.y, f.size.width, f.size.height)
        return None

    def hide_hud(self) -> None:
        def _do() -> None:
            with contextlib.suppress(Exception):
                if self._hud is not None:
                    self._hud.hide()

        AppHelper.callAfter(_do)

    def _install_wake_observer(self) -> None:
        """Drop the cached HUD panel when the Mac wakes from sleep.

        The status pill is built once and kept. After display sleep/wake its
        window-server backing goes stale: dictation still works but the panel's
        orderFront silently no-ops, so the pill never reappears until an app
        restart (which builds it fresh). Releasing it on wake makes the next
        show_hud rebuild it — same as a restart, no restart needed."""
        with contextlib.suppress(Exception):
            from AppKit import NSWorkspace

            def _on_wake(_note) -> None:
                with contextlib.suppress(Exception):
                    if self._hud is not None:
                        self._hud.hide()
                self._hud = None

            nc = NSWorkspace.sharedWorkspace().notificationCenter()
            # Block-based observer (no Obj-C selector target needed); the token is
            # retained so the observer isn't deallocated. Fires on the main thread.
            self._wake_obs = nc.addObserverForName_object_queue_usingBlock_(
                "NSWorkspaceDidWakeNotification", None, None, _on_wake
            )

    def notify(self, title: str, subtitle: str, message: str) -> None:
        """A real system notification — visible without opening the menu. Used
        for the can't-paste fallback so the user knows the text is on the
        clipboard awaiting a manual ⌘V."""
        with contextlib.suppress(Exception):
            AppHelper.callAfter(
                rumps.notification, strip_emoji(title), strip_emoji(subtitle), strip_emoji(message)
            )

    def set_current_mode(self, code: str) -> None:
        self._current = code
        AppHelper.callAfter(self._refresh_checkmarks)
        # Language changed → swap the visible profile group (and its budget meter).
        AppHelper.callAfter(self._populate_profiles_menu, True)

    # ── Tray popover ──────────────────────────────────────────────────────────
    # Everything below only ADDS a front-end; the rumps menu above stays built
    # and is what the user gets when the popover is off or fails to install.
    def _install_popover(self) -> None:
        with contextlib.suppress(Exception):
            pop = tray_popover.TrayPopover(self._popover_handlers(), self._popover_state)
            if pop.install(self._app._nsapp.nsstatusitem):
                self._popover = pop

    def _push_popover(self) -> None:
        """Refresh the page — only while it is on screen (it re-reads the state
        when it opens). Callers are on the main thread already."""
        pop = getattr(self, "_popover", None)
        if pop is not None and pop.is_shown():
            with contextlib.suppress(Exception):
                pop.push()

    def _popover_handlers(self) -> dict:
        """JSON actions from the page → the SAME handlers the menu items use."""

        def _close() -> None:
            if self._popover is not None:
                self._popover.close()

        def _after_close(fn) -> None:
            """Close the popover, give the focus back to the app the user was in
            (we activated ourselves when it opened), then run `fn` off the main
            thread: a paste must land in THAT app, not in Pysar."""
            _close()
            with contextlib.suppress(Exception):
                from AppKit import NSApp

                NSApp().deactivate()
            if fn is not None:
                threading.Timer(0.3, fn).start()

        def _meeting() -> None:
            _close()
            self._toggle_meeting(None)

        def _mode(code) -> None:
            if code in self._mode_items:
                self._make_callback(code)(None)
                self._push_popover()

        def _profile(name) -> None:
            if name in self._profile_items:
                self._make_profile_callback(name)(None)

        def _settings() -> None:
            _close()
            self._open_settings(None)

        def _profiles_screen() -> None:
            _close()
            self._open_settings_to_profiles(None)

        def _quit() -> None:
            _close()
            rumps.quit_application()

        def _paste_again() -> None:
            _after_close(self._on_paste_last)

        def _copy_last() -> None:
            rec = self._last_provider() if self._last_provider else None
            if rec is not None and getattr(rec, "text", ""):
                with contextlib.suppress(Exception):
                    from AppKit import NSPasteboard, NSPasteboardTypeString

                    pb = NSPasteboard.generalPasteboard()
                    pb.clearContents()
                    pb.setString_forType_(rec.text, NSPasteboardTypeString)

        def _stop_dictation() -> None:
            _close()
            self._stop_clicked(None)

        def _toggle_island() -> None:
            self._set_meeting_hidden(not self._meeting_hidden)
            self._push_popover()

        def _start_whisper() -> None:
            if self._on_start_whisper:
                threading.Thread(target=self._on_start_whisper, daemon=True).start()

        def _pick_mic() -> None:
            _close()
            self.open_mic_settings()

        def _set_mic(name) -> None:
            self._set_mic(name or None)
            self._push_popover()

        def _toggle(value) -> None:
            key, on = value.get("key"), bool(value.get("on"))
            if key == "enhance":
                self._set_enhance_enabled(on)
            elif key == "streaming":
                self._set_dictation_mode("streaming" if on else "batch")
            elif key == "save":
                self._set_save(on)
            elif key == "diarize":
                self._set_meeting_diarize(on)
            elif key == "meetMic":
                self._set_meeting_mic(on)
            self._push_popover()

        return {
            "ready": lambda: self._popover.push(),
            "fit": lambda h: self._popover.fit(h),
            "close": _close,
            "toggle_meeting": _meeting,
            "set_mode": _mode,
            "toggle_profile": _profile,
            "edit_profiles": _profiles_screen,
            "open_settings": _settings,
            "quit": _quit,
            "paste_again": _paste_again,
            "copy_last": _copy_last,
            "stop_dictation": _stop_dictation,
            "toggle_island": _toggle_island,
            "start_whisper": _start_whisper,
            "pick_mic": _pick_mic,
            "set_mic": _set_mic,
            "set_toggle": _toggle,
        }

    def _popover_state(self) -> dict:
        """Snapshot for window.pysarState(): the explicit tray state plus what the
        page shows for it, in the current UI language (see tray_state.build_snapshot)."""
        lang = self._lang()
        active = self._active_by_lang.get(lang, set())
        used, budget = budget_usage(self._profiles, list(active), lang)
        keys = {h["action"]: h["label"] for h in self._lang_hotkeys_state() if h["assigned"]}
        langs = [
            {
                "code": code,
                "label": self._popover_lang_name(code),
                "short": LANG_SHORT.get(code, code),
                "key": keys.get(code, ""),
                "on": code == self._current,
                "fav": code in keys,
            }
            for code, _ in self._modes
        ]
        items = [
            {"name": p.get("name", ""), "on": p.get("name", "") in active}
            for p in self._profiles
            if p.get("language", "") == lang
        ]
        rec = None
        with contextlib.suppress(Exception):
            rec = self._last_provider() if self._last_provider else None
        since = self._meeting_since
        shortcuts = [{"key": k, "name": self._popover_lang_name(a)} for a, k in keys.items()]
        shortcuts.append(
            {
                "key": binding_label(PASTE_LAST_HOTKEY["keycode"], PASTE_LAST_HOTKEY["mods"]),
                "name": self._t("pop.pasteAgainKey"),
            }
        )
        tr = {k[4:]: v for k, v in strings(self._ui_lang).items() if k.startswith("pop.")}
        tr["editInSettings"] = self._t("tray.editInSettings")
        tr["quit"] = self._t("tray.quit")
        tr["settings"] = self._t("pop.settings")
        return build_snapshot(
            SnapshotInputs(
                state=self._tstate,
                meeting_mode=self._meeting_mode,
                meeting_elapsed=(time.time() - since) if since else None,
                meeting_levels=self._meeting_levels_for_tray(),
                meeting_mic=bool(self._meeting_capture_mic),
                meeting_hidden=bool(self._meeting_hidden),
                last=rec,
                hotkey=binding_label(self._hotkey["keycode"], self._hotkey["mods"]),
                langs=langs,
                profiles={
                    "items": items,
                    "used": used,
                    "budget": budget,
                    "over": used > budget,
                    "none": self._t("tray.noProfiles", lang=lang),
                },
                mics=list(self._mics),
                current_mic=self._current_mic,
                toggles={
                    "enhance": bool(self._enhance_enabled),
                    "streaming": self._dictation_mode == "streaming",
                    "save": bool(self._save_recordings),
                    "diarize": bool(self._meeting_diarize),
                    "meetMic": bool(self._meeting_capture_mic),
                },
                shortcuts=shortcuts,
                theme=self._ui_theme,
                ui=self._ui_lang,
                t=tr,
            )
        )

    def _popover_lang_name(self, code: str) -> str:
        """Language name without the flag emoji (the popover grid is plain text)."""
        if code in ("auto", "translate"):
            return self._t("pop." + code)
        label = MODE_LABELS.get(code, code)
        head, _, tail = label.partition(" ")
        return tail or head

    def run(self) -> None:
        # When run as a bare python process (dev) the Dock/⌘-Tab name is "Python"
        # with a generic icon. Override both at runtime so that whenever the
        # Settings window flips us to a Regular app, we show as "Pysar".
        self._brand_app()
        # Rebuild the status pill after sleep/wake (stale window backing).
        self._install_wake_observer()
        # Tray popover instead of the rumps menu (flag in config.TRAY_POPOVER).
        # The status item exists only after rumps' initializeStatusBar, so install
        # from its before_start event; any failure leaves the classic menu.
        if tray_popover.enabled():
            rumps.events.before_start.register(self._install_popover)
        # Hide the Dock icon — this is a menu-bar agent, not a windowed app.
        # NSApplicationActivationPolicyAccessory (= 1) keeps the status-bar item
        # alive while removing the Dock tile and the ⌘-Tab entry.
        try:
            from AppKit import NSApplication

            NSApplication.sharedApplication().setActivationPolicy_(1)
        except Exception as e:
            print(f"⚠️ could not hide Dock icon: {e}")
        # First run (no onboarding flag yet): open the welcome window by itself, before
        # the person has to find the menu. The page shows the 3-step intro on load.
        self._schedule_first_run_welcome()
        self._app.run()

    def _schedule_first_run_welcome(self) -> None:
        try:
            from .settings_window import first_run_pending

            if not first_run_pending():
                return
            AppHelper.callLater(1.5, lambda: self._open_settings(None, screen="hist"))
        except Exception as e:
            print(f"⚠️ could not schedule the welcome window: {e}")

    @staticmethod
    def _brand_app() -> None:
        """Set the Dock icon early. (The name is set in _set_app_name before the
        menu is built; the icon is also re-applied in settings_window on the
        accessory→regular switch, which is when the Dock tile actually appears.)
        Cosmetic — any failure is swallowed."""
        from pathlib import Path

        try:
            from AppKit import NSApplication, NSImage

            icns = Path(__file__).resolve().parents[2] / "assets" / "Pysar.icns"
            if icns.exists():
                img = NSImage.alloc().initWithContentsOfFile_(str(icns))
                if img is not None:
                    NSApplication.sharedApplication().setApplicationIconImage_(img)
        except Exception as e:
            print(f"⚠️ could not set Dock icon: {e}")
