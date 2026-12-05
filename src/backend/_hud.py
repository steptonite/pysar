"""The dictation pill: one small floating panel for every dictation state.

States (pill.PillState): listening / recognizing / enhancing / buffering /
inserted / clipboard / cancelled / mic-silent / error. What each state says is
decided by pill.pill_model (GUI-free, unit-tested); this module only DRAWS it.

Design (mock-up processes `d`, 04.12.2026):
- Bottom-centre of the active screen, a capsule (one line) or a card (title,
  progress, buttons). Native NSVisualEffectView material behind, tinted by the
  system for light/dark.
- Level bars, timer, mono flag of the dictation language.
- A *non-activating* panel that is never key: it cannot take focus from the field
  being typed into. It ignores the mouse except in the states that carry buttons
  (clipboard toast, "Undo", "choose microphone") — those clicks work without the
  panel ever becoming key.
- Esc cancels only while a take is alive: a global key monitor is armed then and
  removed right after (EscMonitor).

Every AppKit object here must be touched on the main thread — Tray marshals calls
in via AppHelper.callAfter. render_png() draws a model without any panel, for the
screenshots script (no running app needed).
"""

import contextlib
import math
import threading
import time
from collections import deque
from pathlib import Path

import objc
from AppKit import (
    NSAppearance,
    NSBezierPath,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSImage,
    NSPanel,
    NSView,
    NSVisualEffectView,
)
from Foundation import NSMakeRect

from ..pill_click import Gesture
from ..pill import CLICKABLE_STATES, PillState, level_to_height, pill_model, scroll_offset

_NONACTIVATING_PANEL = 1 << 7
_BACKING_BUFFERED = 2
_STATUS_WINDOW_LEVEL = 25
# CanJoinAllSpaces | Stationary | FullScreenAuxiliary — visible over full-screen apps.
_COLLECTION_ALL_SPACES = (1 << 0) | (1 << 4) | (1 << 8)
_MATERIAL_HUD = 13
_BLEND_BEHIND_WINDOW = 0
_STATE_ACTIVE = 1
_APPEARANCE_NAMES = {"light": "NSAppearanceNameAqua", "dark": "NSAppearanceNameDarkAqua"}

_PILL_H = 44.0
_PAD = 7.0  # capsule side padding
_CARD_PAD = 14.0
_ROW_H = 28.0
_GAP = 10.0
_BOTTOM_GAP = 34.0  # panel bottom above the screen's visible bottom
_BAR_N, _BAR_W, _BAR_GAP, _BAR_H = 14, 3.0, 2.5, 22.0
_FLAGS_DIR = Path(__file__).with_name("flags")

# ── motion constants (04.12 etap 1b) ─────────────────────────────────────────
_FPS = 30.0
_APPEAR_S = 0.35  # spring from below: scale .92 -> 1, fade, 8 pt rise
_APPEAR_SCALE, _APPEAR_DY = 0.92, 8.0
_MORPH_S = 0.25  # capsule width/height morph between states
_XFADE_S = 0.25  # content fade-in on a state change
_HIDE_S = 0.18  # fade + 8 pt drop
_SQUEEZE_S = 0.22  # 'inserted' short squeeze
_FLY_S = 0.45  # text flies into the check
_CHECK_S = 0.30  # check mark is drawn over this time
_ATTACK, _DECAY = 0.65, 0.14  # bar smoothing per frame at 30 fps
_SHIMMER_PERIOD = 1.3
_CANCEL_SEC = 5.0  # mirrors config.CANCEL_UNDO_SEC (ring runs on HUD clock)


def spring(u: float) -> float:
    """Damped spring 0..1 with a small overshoot (~4%) that settles by u=1."""
    u = max(0.0, min(1.0, u))
    if u >= 1.0:
        return 1.0
    return 1.0 - math.exp(-7.0 * u) * math.cos(8.0 * u)


def ease_out(u: float) -> float:
    u = max(0.0, min(1.0, u))
    return 1.0 - (1.0 - u) ** 3


def smooth_bars(cur: list, target: list, attack: float = _ATTACK, decay: float = _DECAY) -> list:
    """One frame of bar smoothing: fast attack, slow decay (pure, unit-tested)."""
    out = []
    for c, t in zip(cur, target):
        out.append(c + (t - c) * (attack if t > c else decay))
    return out


def ring_value(ref: float, since: float, total: float = _CANCEL_SEC) -> float:
    """Smooth countdown ring: last reported fraction minus elapsed/total."""
    return max(0.0, ref - since / total)


def _reduce_motion() -> bool:
    with contextlib.suppress(Exception):
        from AppKit import NSWorkspace

        return bool(NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceMotion())
    return False


def _c(r, g, b, a=1.0):
    return NSColor.colorWithSRGBRed_green_blue_alpha_(r / 255.0, g / 255.0, b / 255.0, a)


_TONES = {
    "rec": (255, 59, 48),
    "ok": (52, 199, 89),
    "warn": (255, 159, 10),
    "acc": (10, 132, 255),
    "neutral": None,  # drawn in the palette's button colour
}


def _palette(dark: bool) -> dict:
    if dark:
        return {
            "text": _c(255, 255, 255, 0.95),
            "mut": _c(255, 255, 255, 0.55),
            "btn": _c(255, 255, 255, 0.14),
            "track": _c(255, 255, 255, 0.16),
            "fill": _c(44, 44, 48, 0.96),
            "edge": _c(255, 255, 255, 0.10),
            "bar": _c(255, 255, 255, 0.85),
            "flat": _c(255, 255, 255, 0.28),
        }
    return {
        "text": _c(0, 0, 0, 0.88),
        "mut": _c(0, 0, 0, 0.50),
        "btn": _c(0, 0, 0, 0.07),
        "track": _c(0, 0, 0, 0.10),
        "fill": _c(250, 250, 252, 0.96),
        "edge": _c(0, 0, 0, 0.10),
        "bar": _c(0, 0, 0, 0.70),
        "flat": _c(0, 0, 0, 0.22),
    }


_flag_cache: dict = {}


def _flag_image(code: str, color):
    """Colour flag chip (flags_v4). Cached per (code, colour)."""
    key = (code, color.description())
    if key in _flag_cache:
        return _flag_cache[key]
    img = None
    with contextlib.suppress(Exception):
        # PNG (pre-rendered from flags_v4/mono SVG): CoreSVG drops masks/clipPaths,
        # which garbles these flags, so the SVGs stay as sources only.
        path = _FLAGS_DIR / f"{code}.png"
        if not path.exists():
            path = _FLAGS_DIR / "auto.png"
        src = NSImage.alloc().initWithContentsOfFile_(str(path))
        if src is not None:
            src.setSize_((18.0, 18.0))
            img = NSImage.alloc().initWithSize_((18.0, 18.0))
            img.lockFocus()
            src.drawInRect_fromRect_operation_fraction_(
                ((0, 0), (18, 18)), ((0, 0), src.size()), 2, 1.0  # SourceOver
            )
            # 04.12: кольорові прапори v4 (автора сподобались), без тонування в моно.
            img.unlockFocus()
    _flag_cache[key] = img
    return img


class _Paint:
    """Pure-Python drawing helpers (kept out of the NSView subclass: PyObjC would
    read every underscore name there as an Objective-C selector)."""

    # ── measuring ────────────────────────────────────────────────────────────
    @staticmethod
    def _font(size, bold=False):
        return NSFont.systemFontOfSize_weight_(size, 0.4 if bold else 0.0)

    def _text_w(self, text, size, bold=False):
        from AppKit import NSString

        attrs = {NSFontAttributeName: self._font(size, bold)}
        return float(NSString.stringWithString_(text).sizeWithAttributes_(attrs).width)

    def _elem_w(self, e):
        k = e[0]
        if k == "icon":
            return 30.0
        if k == "bars":
            return _BAR_N * _BAR_W + (_BAR_N - 1) * _BAR_GAP
        if k == "flag":
            return 18.0
        if k == "timer":
            return self._text_w("0:00", 14, True) + 2
        if k == "esc":
            return self._text_w("esc", 11, True) + 14
        if k == "stack":
            return max(self._text_w(e[1], 14, True), self._text_w(e[2], 12) if e[2] else 0)
        if k == "text":
            return self._text_w(e[1], 14 if e[2] else 13, e[2])
        if k == "sep":
            return 1.0
        if k == "kbd":
            return self._text_w(e[1], 11, True) + 14
        if k == "button":
            return self._text_w(e[2], 12, True) + 22
        if k == "ring":
            return 26.0
        if k in ("close", "expand"):
            return 22.0
        if k == "fly":
            return -_GAP  # zero-footprint: swallows its own gap
        return 0.0  # spacer / progress / preview are flexible

    def _natural_w(self, row):
        w = sum(self._elem_w(e) for e in row) + _GAP * (len(row) - 1)
        return w

    # ── public ───────────────────────────────────────────────────────────────
    @staticmethod
    def _row_h(row):
        if row and row[0][0] == "progress":
            return 6.0
        if row and row[0][0] == "live":
            return 16.0 * int(row[0][2]) + 2.0
        if row and row[0][0] == "full":
            return float(row[0][2])
        if any(e[0] == "stack" for e in row):
            return 36.0
        return _ROW_H

    # ── drawing ──────────────────────────────────────────────────────────────
    def _draw_text(self, text, x, cy, size, color, bold=False, maxw=None):
        from AppKit import NSString

        attrs = {NSFontAttributeName: self._font(size, bold), NSForegroundColorAttributeName: color}
        s = NSString.stringWithString_(text)
        h = float(s.sizeWithAttributes_(attrs).height)
        if maxw is not None:
            from AppKit import NSMutableParagraphStyle, NSParagraphStyleAttributeName

            ps = NSMutableParagraphStyle.alloc().init()
            ps.setLineBreakMode_(4)  # truncate tail — one line, never wraps
            attrs[NSParagraphStyleAttributeName] = ps
            s.drawInRect_withAttributes_(NSMakeRect(x, cy - h / 2, maxw, h), attrs)
        else:
            s.drawAtPoint_withAttributes_((x, cy - h / 2), attrs)

    def _round(self, x, y, w, h, r, color):
        color.setFill()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y, w, h), r, r).fill()

    def _draw_row(self, row, x0, y0, avail, h, pal):
        fixed = sum(self._elem_w(e) for e in row) + _GAP * (len(row) - 1)
        flex = [e for e in row if e[0] in ("spacer", "preview", "progress", "live", "full")]
        extra = max(0.0, avail - fixed)
        share = extra / len(flex) if flex else 0.0
        x, cy = x0, y0 + h / 2
        for e in row:
            k = e[0]
            w = self._elem_w(e) + (share if k in ("spacer", "preview", "progress", "live", "full") else 0.0)
            if k == "icon":
                self._icon(e[1], e[2], x + 1, cy, pal)
            elif k == "bars":
                self._bars(e[1], e[2], x, cy, pal)
            elif k == "flag":
                img = _flag_image(e[1], pal["text"])
                if img is not None:
                    img.drawInRect_fromRect_operation_fraction_respectFlipped_hints_(
                        NSMakeRect(x, cy - 9, 18, 18), ((0, 0), img.size()), 2, 0.9, True, None
                    )
                    # thin ring: a light flag must not melt into the light card (05.12.2026)
                    ring = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x + 0.5, cy - 8.5, 17, 17))
                    ring.setLineWidth_(1.0)
                    pal["text"].colorWithAlphaComponent_(0.28).setStroke()
                    ring.stroke()
            elif k == "timer":
                self._draw_text(e[1], x, cy, 14, pal["text"], True)
            elif k == "esc":
                self._round(x, cy - 10, w, 20, 5, pal["btn"])
                self._draw_text("esc", x + (w - self._text_w("esc", 11, True)) / 2, cy, 11, pal["mut"], True)
                self._hits.append(((x, cy - 10, w, 20), "cancel"))
            elif k == "stack":
                if e[2]:
                    self._draw_text(e[1], x, cy - 9, 14, pal["text"], True, maxw=w + 80)
                    self._draw_text(e[2], x, cy + 9, 12, pal["mut"], maxw=w + 80)
                else:
                    self._draw_text(e[1], x, cy, 14, pal["text"], True, maxw=w + 80)
            elif k == "text":
                self._draw_text(e[1], x, cy, 14 if e[2] else 13, pal["text"] if e[2] else pal["mut"], e[2])
            elif k == "sep":
                pal["edge"].setFill()
                NSBezierPath.fillRect_(NSMakeRect(x, cy - 9, 1, 18))
            elif k == "kbd":
                self._round(x, cy - 10, w, 20, 5, pal["btn"])
                self._draw_text(e[1], x + (w - self._text_w(e[1], 11, True)) / 2, cy, 11, pal["mut"], True)
            elif k == "button":
                self._button(e[1], e[2], e[3], x, cy, w, pal)
            elif k == "ring":
                self._ring(e[1], e[2], x, cy, pal)
            elif k == "preview":
                self._draw_text(e[1], x, cy, 13, pal["mut"], maxw=max(w - 4, 10))
            elif k == "progress":
                self._progress(e[1], x, cy, w, pal)
            elif k == "live":
                self._live(e[1], int(e[2]), x, y0, w, h, pal)
            elif k == "close":
                self._close_btn(x, cy, pal)
            elif k == "expand":
                self._expand_btn(bool(e[1]), x, cy, pal)
            elif k == "full":
                self._full(e[1], x, y0, w, h, pal)
            elif k == "fly":
                self._fly(e[1], x, cy, pal)
            x += w + _GAP

    def _anim_get(self, key, default=None):
        a = getattr(self, "_anim", None)
        return default if not a else a.get(key, default)

    def _icon(self, tone, glyph, x, cy, pal):
        d = 28.0
        rgb = _TONES.get(tone)
        fill = _c(*rgb) if rgb else pal["btn"]
        fill.setFill()
        NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x, cy - d / 2, d, d)).fill()
        ink = _c(255, 255, 255) if rgb else pal["text"]
        ink.setStroke()
        ink.setFill()
        cx = x + d / 2
        p = NSBezierPath.bezierPath()
        p.setLineWidth_(2.0)
        p.setLineCapStyle_(1)
        p.setLineJoinStyle_(1)
        if glyph == "stop":
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(cx - 5, cy - 5, 10, 10), 2, 2
            ).fill()
            self._hits.append(((x, cy - d / 2, d, d), "stop"))  # the red button really stops
            return
        if glyph == "check":
            f = max(0.0, min(1.0, self._anim_get("check", 1.0)))
            a, b, c = (cx - 6, cy + 0.5), (cx - 2, cy + 4.5), (cx + 6, cy - 4)
            l1, l2 = 5.66, 11.7
            cut = f * (l1 + l2)
            p.moveToPoint_(a)
            if cut <= l1:
                k = cut / l1
                p.lineToPoint_((a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k))
            else:
                k = (cut - l1) / l2
                p.lineToPoint_(b)
                p.lineToPoint_((b[0] + (c[0] - b[0]) * k, b[1] + (c[1] - b[1]) * k))
        elif glyph == "x":
            p.moveToPoint_((cx - 4.5, cy - 4.5))
            p.lineToPoint_((cx + 4.5, cy + 4.5))
            p.moveToPoint_((cx + 4.5, cy - 4.5))
            p.lineToPoint_((cx - 4.5, cy + 4.5))
        elif glyph == "warn":  # "!"
            p.moveToPoint_((cx, cy - 6))
            p.lineToPoint_((cx, cy + 1))
            NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(cx - 1.2, cy + 4, 2.4, 2.4)).fill()
        elif glyph == "mic":
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(cx - 2.5, cy - 7, 5, 10), 2.5, 2.5
            ).fill()
            p.moveToPoint_((cx - 5, cy - 1))
            p.curveToPoint_controlPoint1_controlPoint2_((cx + 5, cy - 1), (cx - 5, cy + 6), (cx + 5, cy + 6))
            p.moveToPoint_((cx, cy + 5))
            p.lineToPoint_((cx, cy + 8))
        elif glyph == "wave":
            for i, hh in enumerate((4, 9, 6, 11, 5)):
                p.moveToPoint_((cx - 6 + i * 3, cy - hh / 2))
                p.lineToPoint_((cx - 6 + i * 3, cy + hh / 2))
        elif glyph == "spark":
            p.moveToPoint_((cx, cy - 7))
            p.lineToPoint_((cx + 2, cy - 2))
            p.lineToPoint_((cx + 7, cy))
            p.lineToPoint_((cx + 2, cy + 2))
            p.lineToPoint_((cx, cy + 7))
            p.lineToPoint_((cx - 2, cy + 2))
            p.lineToPoint_((cx - 7, cy))
            p.lineToPoint_((cx - 2, cy - 2))
            p.closePath()
            p.fill()
            return
        elif glyph == "thermo":  # cooling: thermometer (own icon, no emoji)
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(cx - 1.8, cy - 8, 3.6, 11), 1.8, 1.8
            ).stroke()
            NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(cx - 3.4, cy + 1.6, 6.8, 6.8)).fill()
            p.moveToPoint_((cx, cy - 3))
            p.lineToPoint_((cx, cy + 3))
            p.moveToPoint_((cx + 4.5, cy - 6))
            p.lineToPoint_((cx + 7, cy - 6))
            p.moveToPoint_((cx + 4.5, cy - 2.5))
            p.lineToPoint_((cx + 7, cy - 2.5))
        elif glyph == "voices":  # speaker split: two heads and shoulders
            for dx in (-3.6, 3.6):
                NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(cx + dx - 2.2, cy - 6.6, 4.4, 4.4)).stroke()
                p.moveToPoint_((cx + dx - 4.2, cy + 6.4))
                p.curveToPoint_controlPoint1_controlPoint2_(
                    (cx + dx + 4.2, cy + 6.4), (cx + dx - 4.2, cy - 0.6), (cx + dx + 4.2, cy - 0.6)
                )
        elif glyph == "paste":
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(cx - 5, cy - 6, 10, 12), 2, 2
            ).stroke()
            p.moveToPoint_((cx - 2, cy - 1))
            p.lineToPoint_((cx + 2, cy - 1))
            p.moveToPoint_((cx - 2, cy + 3))
            p.lineToPoint_((cx + 2, cy + 3))
        p.stroke()

    def _bars(self, levels, flat, x, cy, pal):
        n = _BAR_N
        vals = list(levels)[-n:]
        vals = [0.0] * (n - len(vals)) + vals
        sm = self._anim_get("bars")
        if sm and not flat:
            vals = list(sm)
        pulse = self._anim_get("pulse")  # phase seconds, None = static
        for i in range(n):
            if flat:
                hh, col, d = 3.0, pal["flat"], 0.0
                if pulse is not None:  # dots with a soft travelling pulse
                    k = 0.5 + 0.5 * math.sin(2 * math.pi * (pulse / 1.4) - i * 0.55)
                    hh = 3.0 + 1.6 * k
                    col = col.colorWithAlphaComponent_(min(1.0, col.alphaComponent() * (0.7 + 0.9 * k)))
                    d = (hh - 3.0) / 2
                self._round(x + i * (_BAR_W + _BAR_GAP) - d, cy - hh / 2, _BAR_W + 2 * d, hh, hh / 2, col)
                continue
            hh, col = 3.0 + max(0.0, min(1.0, vals[i])) * (_BAR_H - 3.0), pal["bar"]
            self._round(x + i * (_BAR_W + _BAR_GAP), cy - hh / 2, _BAR_W, hh, 1.5, col)

    def _button(self, action, label, primary, x, cy, w, pal):
        bh = 28.0
        rect = NSMakeRect(x, cy - bh / 2, w, bh)
        self._round(x, cy - bh / 2, w, bh, 7, _c(*_TONES["acc"]) if primary else pal["btn"])
        self._draw_text(label, x + 11, cy, 12, _c(255, 255, 255) if primary else pal["text"], True)
        self._hits.append(((rect.origin.x, rect.origin.y, rect.size.width, rect.size.height), action))

    def _live(self, text, lines, x, y0, w, h, pal):
        """Running / ready text: wraps to `lines`, tail-truncated."""
        from AppKit import NSMutableParagraphStyle, NSParagraphStyleAttributeName, NSString

        ps = NSMutableParagraphStyle.alloc().init()
        ps.setLineBreakMode_(4 if lines == 1 else 0)
        attrs = {
            NSFontAttributeName: self._font(13),
            NSForegroundColorAttributeName: pal["text"],
            NSParagraphStyleAttributeName: ps,
        }
        NSString.stringWithString_(text).drawInRect_withAttributes_(NSMakeRect(x, y0 + 1, w, h - 2), attrs)

    def _close_btn(self, x, cy, pal):
        d = 22.0
        self._round(x, cy - d / 2, d, d, d / 2, pal["btn"])
        pal["mut"].setStroke()
        p = NSBezierPath.bezierPath()
        p.setLineWidth_(1.6)
        p.setLineCapStyle_(1)
        cx = x + d / 2
        p.moveToPoint_((cx - 3.5, cy - 3.5))
        p.lineToPoint_((cx + 3.5, cy + 3.5))
        p.moveToPoint_((cx + 3.5, cy - 3.5))
        p.lineToPoint_((cx - 3.5, cy + 3.5))
        p.stroke()
        self._hits.append(((x, cy - d / 2, d, d), "close"))

    def _expand_btn(self, expanded, x, cy, pal):
        d = 22.0
        self._round(x, cy - d / 2, d, d, d / 2, pal["btn"])
        pal["mut"].setStroke()
        p = NSBezierPath.bezierPath()
        p.setLineWidth_(1.6)
        p.setLineCapStyle_(1)
        p.setLineJoinStyle_(1)
        cx, k = x + d / 2, (-1.0 if expanded else 1.0)  # chevron down = expand, up = collapse
        p.moveToPoint_((cx - 4, cy - 2 * k))
        p.lineToPoint_((cx, cy + 2 * k))
        p.lineToPoint_((cx + 4, cy - 2 * k))
        p.stroke()
        self._hits.append(((x, cy - d / 2, d, d), "expand"))

    def _full(self, text, x, y0, w, h, pal):
        """The whole running text in a fixed box; wheel-scrollable, sticks to the newest line."""
        from AppKit import NSGraphicsContext, NSMutableParagraphStyle, NSParagraphStyleAttributeName, NSString

        ps = NSMutableParagraphStyle.alloc().init()
        ps.setLineBreakMode_(0)
        attrs = {NSFontAttributeName: self._font(13), NSForegroundColorAttributeName: pal["text"],
                 NSParagraphStyleAttributeName: ps}
        s = NSString.stringWithString_(text)
        total = float(s.boundingRectWithSize_options_attributes_((w - 8, 1e6), 1, attrs).size.height) + 4
        maxoff = max(0.0, total - h)
        off = maxoff if getattr(self, "_stick", True) else min(getattr(self, "_scroll", 0.0), maxoff)
        self._maxoff = maxoff
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath.clipRect_(NSMakeRect(x, y0, w, h))
        s.drawInRect_withAttributes_(NSMakeRect(x, y0 - off, w - 8, total), attrs)
        NSGraphicsContext.restoreGraphicsState()
        if maxoff > 0:  # thin scroll indicator
            th = max(18.0, h * h / total)
            ty = y0 + (h - th) * (off / maxoff)
            self._round(x + w - 3, ty, 3, th, 1.5, pal["flat"])

    def _fly(self, text, x, cy, pal):
        """Insert animation: the text flies left into the check mark, shrinking."""
        f = self._anim_get("fly", 1.0)
        if f >= 1.0:
            return
        e = ease_out(f)
        size = 13.0 - 8.0 * e
        sx = x + 4 - (x + 4 - 17.0) * e  # ends on the icon centre
        alpha = 1.0 - e * e
        col = pal["text"].colorWithAlphaComponent_(alpha)
        short = text if len(text) <= 18 else text[:17] + "…"
        self._draw_text(short, sx, cy, size, col, True)

    def _ring(self, frac, label, x, cy, pal):
        live = self._anim_get("ring")
        if live is not None:  # HUD clock: smooth, label derived from it
            frac = live
            label = str(int(math.ceil(frac * _CANCEL_SEC - 1e-6))) if frac > 0 else "0"
        r = 11.0
        centre = (x + 13, cy)
        pal["track"].setStroke()
        track = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x + 2, cy - r, 2 * r, 2 * r))
        track.setLineWidth_(3.0)
        track.stroke()
        arc = NSBezierPath.bezierPath()
        arc.setLineWidth_(3.0)
        arc.setLineCapStyle_(1)
        # flipped view: clockwise on screen = increasing angle; start at 12 o'clock
        arc.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
            centre, r, -90.0, -90.0 + 360.0 * max(0.0, min(1.0, frac)), False
        )
        _c(*_TONES["acc"]).setStroke()
        arc.stroke()
        self._draw_text(label, x + 13 - self._text_w(label, 10, True) / 2, cy, 10, pal["text"], True)

    def _progress(self, frac, x, cy, w, pal):
        self._round(x, cy - 3, w, 6, 3, pal["track"])
        if frac is None:  # unknown length: shimmer chunk sliding along the track
            ph = self._anim_get("shimmer")
            if ph is None:  # static (screenshots / reduce motion): chunk in the middle
                self._round(x + w * 0.325, cy - 3, w * 0.35, 6, 3, _c(*_TONES["acc"]))
            else:
                from AppKit import NSGraphicsContext

                NSGraphicsContext.saveGraphicsState()
                NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, cy - 3, w, 6), 3, 3).addClip()
                cw = w * 0.35
                u = (ph % _SHIMMER_PERIOD) / _SHIMMER_PERIOD
                cx0 = x - cw + (w + cw) * ease_out(u) * 0.5 + (w + cw) * u * 0.5
                self._round(cx0, cy - 3, cw, 6, 3, _c(*_TONES["acc"], 0.9))
                NSGraphicsContext.restoreGraphicsState()
        else:
            self._round(x, cy - 3, max(6.0, w * max(0.0, min(1.0, frac))), 6, 3, _c(*_TONES["acc"]))




def _local_xy(view, event):
    p = view.convertPoint_fromView_(event.locationInWindow(), None)
    return p.x, p.y


class PillView(NSView, _Paint):
    """Draws a pill_model(). Flipped (top-left origin). Holds the button hit-rects."""

    def initWithFrame_(self, frame):
        self = objc.super(PillView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._model = None
        self._dark = True
        self._hits = []  # [(NSRect-like tuple, action_id)]
        self._on_action = None
        self._on_moved = None
        self._on_reset = None
        self._drag0 = None
        self._dragged = False
        self._standalone = False  # draw our own capsule background (screenshots)
        self._radius = 22.0
        self._scroll, self._stick, self._maxoff = 0.0, True, 0.0
        self._anim = None  # live animation values from StatusHUD's tick (None = static)
        return self

    def isFlipped(self):
        return True

    def acceptsFirstMouse_(self, _event):
        return True  # a click on a button works without activating anything

    def mouseDown_(self, event):
        # 04.12 (zhyvo2): a button press must never be eaten by the drag logic.
        self._drag0 = None
        self._dragged = False
        x, y = _local_xy(self, event)
        self._gesture = Gesture()
        self._gesture.down(self._hits, x, y, int(event.clickCount()))
        try:
            from AppKit import NSEvent

            m, win = NSEvent.mouseLocation(), self.window()
            o = win.frame().origin
            self._drag0 = (m.x, m.y, o.x, o.y)
        except Exception:
            self._drag0 = None

    def mouseDragged_(self, event):
        try:
            g = getattr(self, "_gesture", None)
            if g is None or not self._drag0:
                return
            x, y = _local_xy(self, event)
            if not g.move(x, y):
                return
            from AppKit import NSEvent

            m = NSEvent.mouseLocation()
            x0, y0, ox, oy = self._drag0
            self._dragged = True
            self.window().setFrameOrigin_((ox + m.x - x0, oy + m.y - y0))
        except Exception:
            pass

    def mouseUp_(self, event):
        g, self._gesture = getattr(self, "_gesture", None), None
        self._drag0 = None
        if g is None:
            return
        try:
            x, y = _local_xy(self, event)
            kind, action = g.up(self._hits, x, y)
            if kind == "click" and self._on_action:
                self._on_action(action)
            elif kind == "reset" and self._on_reset:
                self._on_reset()
            elif kind == "drag" and self._dragged and self._on_moved:
                self._on_moved()
        except Exception:
            pass
        self._dragged = False

    def scrollWheel_(self, event):
        mo = getattr(self, "_maxoff", 0.0)
        if mo <= 0:
            return
        k = 1.0 if event.hasPreciseScrollingDeltas() else 8.0
        cur = mo if self._stick else self._scroll
        new = scroll_offset(cur, float(event.scrollingDeltaY()) * k, mo)
        self._scroll, self._stick = new, new >= mo - 1.0
        self.setNeedsDisplay_(True)

    def setModel_dark_(self, model, dark):
        self._model, self._dark = model, bool(dark)
        self._radius = _PILL_H / 2 if model["layout"] == "pill" else 18.0
        self.setNeedsDisplay_(True)

    def fittingSize_(self, model):
        """(w, h) of the model's content."""
        if model["layout"] == "pill":
            w = 2 * _PAD + self._natural_w(model["rows"][0])
            return max(w, 150.0), _PILL_H
        rows = model["rows"]
        # Never narrower than the widest row's content (a long sub-title must not
        # push the esc key outside the card).
        w = max(model.get("width") or 300.0, 2 * _CARD_PAD + max(self._natural_w(r) for r in rows) + 4)
        h = 2 * _CARD_PAD + sum(self._row_h(r) for r in rows) + _GAP * (len(rows) - 1)
        return w, h

    def drawRect_(self, _rect):
        m = self._model
        if not m:
            return
        pal = _palette(self._dark)
        b = self.bounds()
        if self._standalone:
            path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(0.5, 0.5, b.size.width - 1, b.size.height - 1), self._radius, self._radius
            )
            pal["fill"].setFill()
            path.fill()
            pal["edge"].setStroke()
            path.setLineWidth_(1.0)
            path.stroke()
        self._hits = []
        if m["layout"] == "pill":
            self._draw_row(m["rows"][0], _PAD, 0.0, b.size.width - 2 * _PAD, _PILL_H, pal)
        else:
            y = _CARD_PAD
            for row in m["rows"]:
                rh = self._row_h(row)
                self._draw_row(row, _CARD_PAD, y, b.size.width - 2 * _CARD_PAD, rh, pal)
                y += rh + _GAP



_mask_cache: dict = {}


def _mask_image(radius: float):
    """Stretchable rounded-rect mask for NSVisualEffectView.maskImage: the only
    reliable way to clip the blur material (layer.cornerRadius alone left the
    square corners visible when the text card appeared, 05.12.2026)."""
    key = round(float(radius) * 2) / 2
    img = _mask_cache.get(key)
    if img is None:
        from AppKit import NSImage

        side = 2 * key + 2

        def _draw(rect):
            NSColor.blackColor().set()
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, key, key).fill()
            return True

        img = NSImage.imageWithSize_flipped_drawingHandler_((side, side), False, _draw)
        img.setCapInsets_((key + 1, key + 1, key + 1, key + 1))
        img.setResizingMode_(1)  # stretch the middle, keep the corners
        _mask_cache[key] = img
    return img


def _pos_file():
    from ..paths import data_dir

    return data_dir() / "pill_pos.json"


def _screens() -> list:
    from AppKit import NSScreen

    out = []
    for sc in NSScreen.screens():
        vf = sc.visibleFrame()
        try:
            key = sc.deviceDescription()["NSScreenNumber"]
        except Exception:
            key = "main"
        out.append((key, (vf.origin.x, vf.origin.y, vf.size.width, vf.size.height)))
    return out


class _PillPanel(NSPanel):
    def canBecomeKeyWindow(self):
        return False

    def canBecomeMainWindow(self):
        return False


class EscMonitor:
    """Global Esc watcher, armed only while a take is alive. It listens (cannot
    swallow the key) and is removed right after, so Esc is untouched the rest of
    the time. Needs no extra permission beyond what the hotkeys already have."""

    def __init__(self):
        self._mon = None

    def arm(self, callback) -> None:
        if self._mon is not None:
            return
        with contextlib.suppress(Exception):
            from AppKit import NSEvent

            def _h(ev):
                if ev.keyCode() == 53:  # Esc
                    threading.Thread(target=callback, daemon=True).start()

            self._mon = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(1 << 10, _h)  # KeyDown

    def disarm(self) -> None:
        if self._mon is not None:
            with contextlib.suppress(Exception):
                from AppKit import NSEvent

                NSEvent.removeMonitor_(self._mon)
            self._mon = None


class StatusHUD:
    """The pill. `show_pill` is the entry point; `show` keeps the old
    (text, theme, state, anchor) signature for callers that only have a string."""

    def __init__(self):
        self._panel = None
        self._effect = None
        self._view = None
        self._visible = False
        self._state = None
        self._levels = deque(maxlen=_BAR_N)
        self._ctx: dict = {}
        self._call: dict = {}  # extras of the state currently shown
        self._on_action = None
        # animation state (all main-thread)
        self._timer = None
        self._hiding = False
        self._hide_t0 = 0.0
        self._hide_rect = None
        self._appear_t0 = None
        self._state_t0 = 0.0
        self._xfade_t0 = None
        self._fa = None  # frame animation {from,to,t0,dur,curve,rf,rt}
        self._target = None  # (x, y, w, h) of the resting frame
        self._last_set = None
        self._bar_s = [0.0] * _BAR_N
        self._ring_ref = None  # (fraction, monotonic time)
        self._expanded = False  # whole-text view of the listening card
        self._theme_last = "auto"
        self._radius_set = None

    def set_action_handler(self, fn) -> None:
        self._on_action = fn

    # ── build ────────────────────────────────────────────────────────────────
    def _build(self) -> None:
        panel = _PillPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0.0, 0.0), (200.0, _PILL_H)), _NONACTIVATING_PANEL, _BACKING_BUFFERED, False
        )
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setLevel_(_STATUS_WINDOW_LEVEL)
        panel.setIgnoresMouseEvents_(False)  # 04.12: draggable by its background
        panel.setHidesOnDeactivate_(False)
        panel.setHasShadow_(True)
        with contextlib.suppress(Exception):
            panel.setCollectionBehavior_(_COLLECTION_ALL_SPACES)
        effect = NSVisualEffectView.alloc().initWithFrame_(((0.0, 0.0), (200.0, _PILL_H)))
        effect.setMaterial_(_MATERIAL_HUD)
        effect.setBlendingMode_(_BLEND_BEHIND_WINDOW)
        effect.setState_(_STATE_ACTIVE)
        effect.setWantsLayer_(True)
        view = PillView.alloc().initWithFrame_(((0.0, 0.0), (200.0, _PILL_H)))
        view._on_action = self._dispatch
        view._on_moved = self._pill_moved
        view._on_reset = self._pill_reset
        view.setAutoresizingMask_(18)  # width + height sizable
        effect.addSubview_(view)
        panel.setContentView_(effect)
        self._panel, self._effect, self._view = panel, effect, view

    def _set_radius(self, radius: float) -> None:
        """Round the blur material AND the layer: no square corners behind the capsule."""
        if self._effect is None or radius == self._radius_set:
            return
        self._radius_set = radius
        with contextlib.suppress(Exception):
            self._effect.setMaskImage_(_mask_image(radius))
        if self._effect.layer() is not None:
            self._effect.layer().setCornerRadius_(radius)
            self._effect.layer().setMasksToBounds_(True)
        with contextlib.suppress(Exception):
            self._panel.invalidateShadow()

    def _dispatch(self, action: str) -> None:
        if action == "expand":  # pure view state: toggle here, on the main thread
            self._expanded = not self._expanded
            with contextlib.suppress(Exception):
                self._view._scroll, self._view._stick = 0.0, True
                if self._state is not None:
                    self._render(self._state, self._ctx.get("ui_lang", "uk"), self._theme_last)
            return
        if self._on_action:
            threading.Thread(target=self._on_action, args=(action,), daemon=True).start()

    def _apply_theme(self, theme: str) -> bool:
        """Force the panel appearance; returns True when the result is dark."""
        name = _APPEARANCE_NAMES.get(theme)
        with contextlib.suppress(Exception):
            self._panel.setAppearance_(NSAppearance.appearanceNamed_(name) if name else None)
        with contextlib.suppress(Exception):
            eff = self._panel.effectiveAppearance()
            best = eff.bestMatchFromAppearancesWithNames_(list(_APPEARANCE_NAMES.values()))
            return best == "NSAppearanceNameDarkAqua"
        return True

    def _reposition(self, w: float, h: float) -> None:
        from AppKit import NSScreen

        screen = NSScreen.mainScreen()
        if screen is None:
            return
        vf = screen.visibleFrame()
        x = vf.origin.x + (vf.size.width - w) / 2.0
        y = vf.origin.y + _BOTTOM_GAP
        with contextlib.suppress(Exception):
            from .. import pill_pos

            hit = pill_pos.resolve(pill_pos.load(_pos_file()), _screens(), w, h)
            if hit is not None:
                x, y = hit[0], hit[1]
        new = (x, y, w, h)
        old = self._target
        self._target = new
        if old is None or old == new:
            if self._fa is None:
                self._apply_frame(new)
            return
        if not self._visible or self._hiding or _reduce_motion():
            self._fa = None
            self._apply_frame(new)
            return
        cur = self._last_set or old
        radius = lambda r: r[3] / 2.0 if r[3] <= _PILL_H + 1 else 18.0  # noqa: E731
        self._fa = {"from": cur, "to": new, "t0": time.monotonic(), "dur": _MORPH_S, "curve": ease_out,
                    "rf": radius(cur), "rt": radius(new)}

    def _pill_moved(self) -> None:
        """User dropped the pill: remember where (fractions of its screen)."""
        with contextlib.suppress(Exception):
            from .. import pill_pos

            f = self._panel.frame()
            x, y, w, h = f.origin.x, f.origin.y, f.size.width, f.size.height
            cx, cy = x + w / 2.0, y + h / 2.0
            for key, vf in _screens():
                if vf[0] <= cx <= vf[0] + vf[2] and vf[1] - h <= cy <= vf[1] + vf[3] + h:
                    x, y = pill_pos.clamp_xy(x, y, vf, w, h)
                    pill_pos.save(_pos_file(), pill_pos.to_saved(x, y, w, h, vf, key))
                    self._fa = None
                    self._target = self._last_set = (x, y, w, h)
                    self._apply_frame_force((x, y, w, h))
                    return

    def _pill_reset(self) -> None:
        with contextlib.suppress(Exception):
            from .. import pill_pos

            pill_pos.save(_pos_file(), None)
            f = self._panel.frame()
            self._reposition(f.size.width, f.size.height)

    def _apply_frame_force(self, r) -> None:
        self._panel.setFrame_display_(((r[0], r[1]), (r[2], r[3])), True)

    def _apply_frame(self, r) -> None:
        if r == self._last_set:
            return
        self._last_set = r
        self._panel.setFrame_display_(((r[0], r[1]), (r[2], r[3])), True)

    # ── public ───────────────────────────────────────────────────────────────
    def push_level(self, level: float, elapsed: float, ui_lang: str, theme: str) -> None:
        """~10 Hz while recording: refresh bars + timer without re-animating."""
        with contextlib.suppress(Exception):
            if self._state not in (PillState.LISTENING, PillState.MIC_SILENT) or not self._visible:
                return
            self._levels.append(level_to_height(level))
            self._ctx["elapsed"] = elapsed
            self._render(self._state, ui_lang, theme)  # timer text + bar targets

    def show_pill(self, state, theme: str = "auto", ui_lang: str = "uk", **ctx) -> None:
        with contextlib.suppress(Exception):
            st = PillState.coerce(state)
            first = self._panel is None
            if first:
                self._build()
            changed = st is not self._state
            if changed:
                if not self._visible:
                    self._levels.clear()
                    self._bar_s = [0.0] * _BAR_N
            # Per-state extras (title/sub/preview/esc…) live only for this state;
            # only elapsed/flag carry across states of one take.
            for k in ("elapsed", "flag"):
                if k in ctx:
                    self._ctx[k] = ctx[k]
            self._call = {k: v for k, v in ctx.items() if k not in ("elapsed", "flag")}
            appearing = not self._visible
            if appearing:
                self._hiding = False
                self._target = None  # appear animation builds its own start frame
                self._last_set = None
                self._fa = None
            now = time.monotonic()
            if changed or appearing:
                self._state_t0 = now
                if st is PillState.CANCELLED:
                    self._ring_ref = (float(ctx.get("ring", 1.0)), now)
                if changed and not appearing:
                    self._xfade_t0 = now
            if st is PillState.CANCELLED and "ring" in ctx and not (changed or appearing):
                self._ring_ref = (float(ctx["ring"]), now)  # re-sync, no jump: it is the same clock
            self._state = st
            self._visible = True
            self._render(st, ui_lang, theme)
            self._panel.setIgnoresMouseEvents_(False)  # always draggable (buttons only in CLICKABLE_STATES)
            if appearing:
                self._begin_appear(now)
            self._panel.orderFrontRegardless()
            self._start_timer()

    def show(self, text: str, theme: str = "auto", state: str = "listening", anchor=None, icon=None) -> None:
        """Legacy entry: a ready string + an old state name. Listening keeps its
        bars/timer (the text is the state's own label, not drawn)."""
        st = PillState.coerce(state)
        if st in (PillState.LISTENING,):
            self.show_pill(st, theme, self._ctx.get("ui_lang", "uk"))
        else:
            self.show_pill(st, theme, self._ctx.get("ui_lang", "uk"), title=text, sub="", esc=False, icon=icon)

    def set_context(self, **ctx) -> None:
        self._ctx.update(ctx)

    def _render(self, st: PillState, ui_lang: str, theme: str) -> None:
        self._ctx["ui_lang"] = ui_lang
        ctx = {**self._call, **self._ctx}
        ctx["levels"] = list(self._levels)
        ctx["expanded"] = self._expanded
        self._theme_last = theme
        model = pill_model(st, ui_lang, **ctx)
        dark = self._apply_theme(theme)
        self._view.setModel_dark_(model, dark)
        w, h = self._view.fittingSize_(model)
        radius = h / 2.0 if model["layout"] == "pill" else 18.0
        self._set_radius(radius)
        self._reposition(w, h)

    # ── animation ────────────────────────────────────────────────────────────
    def _begin_appear(self, now: float) -> None:
        self._appear_t0 = now
        self._panel.setAlphaValue_(0.0)
        if self._target is None:
            return
        x, y, w, h = self._target
        if _reduce_motion():
            return  # fade only
        sw, sh = w * _APPEAR_SCALE, h * _APPEAR_SCALE
        start = (x + (w - sw) / 2, y - _APPEAR_DY + (h - sh) / 2, sw, sh)
        self._fa = {"from": start, "to": self._target, "t0": now, "dur": _APPEAR_S, "curve": spring,
                    "rf": start[3] / 2.0 if start[3] <= _PILL_H + 1 else 18.0, "rt": h / 2.0 if h <= _PILL_H + 1 else 18.0}
        self._apply_frame(start)

    def _start_timer(self) -> None:
        if self._timer is not None:
            return
        with contextlib.suppress(Exception):
            from Foundation import NSTimer

            self._timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(1.0 / _FPS, True, lambda _t: self._tick())

    def _stop_timer(self) -> None:
        if self._timer is not None:
            with contextlib.suppress(Exception):
                self._timer.invalidate()
            self._timer = None

    def _tick(self) -> None:
        """One animation frame (main thread, ~30 fps, only while the pill lives)."""
        try:
            self._tick_inner()
        except Exception:  # an animation glitch must never take the app down
            pass

    def _tick_inner(self) -> None:
        if self._panel is None:
            self._stop_timer()
            return
        now = time.monotonic()
        reduce = _reduce_motion()
        if self._hiding:
            u = (now - self._hide_t0) / _HIDE_S
            if u >= 1.0:
                self._hiding = False
                self._panel.orderOut_(None)
                self._panel.setAlphaValue_(1.0)
                self._stop_timer()
                return
            self._panel.setAlphaValue_(1.0 - ease_out(u))
            r = self._hide_rect
            if r is not None and not reduce:
                self._apply_frame((r[0], r[1] - _APPEAR_DY * ease_out(u), r[2], r[3]))
            return
        if not self._visible:
            self._stop_timer()
            return
        t_state = now - self._state_t0
        # frame: morph / appear spring, then the inserted squeeze on top
        base = self._target
        radius = None
        if self._fa is not None:
            fa = self._fa
            u = (now - fa["t0"]) / fa["dur"]
            e = fa["curve"](u)
            a, b = fa["from"], fa["to"]
            base = tuple(a[i] + (b[i] - a[i]) * e for i in range(4))
            radius = fa["rf"] + (fa["rt"] - fa["rf"]) * min(1.0, ease_out(u))
            if u >= 1.0:
                self._fa = None
                base = b
        if base is not None:
            if self._state is PillState.INSERTED and not reduce and 0.0 <= t_state - 0.1 < _SQUEEZE_S:
                k = 1.0 - 0.05 * math.sin(math.pi * (t_state - 0.1) / _SQUEEZE_S)
                x, y, w, h = base
                base = (x + w * (1 - k) / 2, y + h * (1 - k) / 2, w * k, h * k)
            self._apply_frame(base)
            if radius is not None:
                self._set_radius(round(radius * 2) / 2)
        # alpha of the panel (appear) and of the content (state crossfade)
        if self._appear_t0 is not None:
            ua = (now - self._appear_t0) / (_APPEAR_S * 0.6)
            self._panel.setAlphaValue_(min(1.0, ua))
            if ua >= 1.0:
                self._appear_t0 = None
        if self._xfade_t0 is not None:
            ux = (now - self._xfade_t0) / _XFADE_S
            self._view.setAlphaValue_(1.0 if ux >= 1.0 else 0.15 + 0.85 * ease_out(ux))
            if ux >= 1.0:
                self._xfade_t0 = None
        # live values for the view
        st = self._state
        target = ([0.0] * _BAR_N + list(self._levels))[-_BAR_N:]
        self._bar_s = smooth_bars(self._bar_s, target) if st is PillState.LISTENING else smooth_bars(self._bar_s, [0.0] * _BAR_N)
        anim = {"bars": self._bar_s}
        if not reduce:
            anim["shimmer"] = now
            if st is PillState.MIC_SILENT:
                anim["pulse"] = now
        has_fly = any(e[0] == "fly" for r in (getattr(self._view, "_model", None) or {}).get("rows", []) for e in r)
        if has_fly and not reduce:
            anim["fly"] = min(1.0, t_state / _FLY_S)
            anim["check"] = min(1.0, max(0.0, (t_state - _FLY_S * 0.7) / _CHECK_S))
        else:
            anim["check"] = 1.0 if reduce else min(1.0, max(0.0, (t_state - 0.05) / _CHECK_S))
        if st is PillState.CANCELLED and self._ring_ref is not None:
            anim["ring"] = ring_value(self._ring_ref[0], now - self._ring_ref[1])
        self._view._anim = anim
        busy = st in (PillState.LISTENING, PillState.MIC_SILENT, PillState.RECOGNIZING,
                      PillState.ENHANCING, PillState.BUFFERING, PillState.CANCELLED)
        if busy or t_state < 1.0 or self._fa is not None or self._xfade_t0 is not None:
            self._view.setNeedsDisplay_(True)

    def hide(self) -> None:
        with contextlib.suppress(Exception):
            was = self._visible
            self._visible = False
            self._state = None
            self._levels.clear()
            self._ctx.pop("elapsed", None)
            self._call = {}
            self._ring_ref = None
            self._fa = None
            self._expanded = False
            if self._panel is None:
                return
            self._view.setAlphaValue_(1.0)
            self._view._anim = None
            if was and not self._hiding:
                self._hiding = True
                self._hide_t0 = time.monotonic()
                self._hide_rect = self._last_set
                self._start_timer()
            elif not was and not self._hiding:
                self._panel.orderOut_(None)


class _Backdrop(NSView):
    """Flat wallpaper-ish tone behind the capsule in screenshots."""

    def setTone_(self, rgb):
        self._tone = rgb

    def drawRect_(self, rect):
        r, g, b = getattr(self, "_tone", (128, 128, 128))
        _c(r, g, b).setFill()
        NSBezierPath.fillRect_(self.bounds())


def render_png(model: dict, path: str, dark: bool, scale: float = 2.0, backdrop=None) -> tuple:
    """Draw `model` to a PNG without a panel or a running app (screenshots script).
    `backdrop` is an (r, g, b) wallpaper tone around the capsule. Returns (w, h)."""
    from AppKit import NSApplication, NSBitmapImageRep, NSPNGFileType

    NSApplication.sharedApplication()
    view = PillView.alloc().initWithFrame_(((0.0, 0.0), (10.0, 10.0)))
    view._standalone = True
    w, h = view.fittingSize_(model)
    margin = 28.0
    tw, th = w + 2 * margin, h + 2 * margin
    host = _Backdrop.alloc().initWithFrame_(((0.0, 0.0), (tw, th)))
    host.setTone_(backdrop or ((70, 62, 98) if dark else (205, 214, 228)))
    view.setFrame_(((margin, margin), (w, h)))
    view.setModel_dark_(model, dark)
    host.addSubview_(view)
    host.setAppearance_(NSAppearance.appearanceNamed_(_APPEARANCE_NAMES["dark" if dark else "light"]))
    rep = host.bitmapImageRepForCachingDisplayInRect_(host.bounds())
    host.cacheDisplayInRect_toBitmapImageRep_(host.bounds(), rep)
    data = rep.representationUsingType_properties_(NSPNGFileType, {})
    data.writeToFile_atomically_(path, True)
    return int(rep.pixelsWide()), int(rep.pixelsHigh())
