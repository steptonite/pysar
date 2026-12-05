"""Remembered position of the dictation pill (pure logic, no AppKit).

Stored as the pill's horizontal centre and bottom edge as fractions of the
screen's visible frame, plus a screen key. If the screen is gone or the spot
would fall off-screen, the default (bottom centre) is used.
"""

from __future__ import annotations

import json
from pathlib import Path


def default_xy(vf: tuple, w: float, h: float, bottom_gap: float) -> tuple[float, float]:
    vx, vy, vw, _vh = vf
    return vx + (vw - w) / 2.0, vy + bottom_gap


def clamp_xy(x: float, y: float, vf: tuple, w: float, h: float) -> tuple[float, float]:
    vx, vy, vw, vh = vf
    return min(max(x, vx), vx + max(vw - w, 0.0)), min(max(y, vy), vy + max(vh - h, 0.0))


def to_saved(x: float, y: float, w: float, h: float, vf: tuple, key) -> dict:
    vx, vy, vw, vh = vf
    return {"key": str(key), "fx": (x + w / 2.0 - vx) / vw, "fy": (y - vy) / vh}


def resolve(saved, screens: list, w: float, h: float):
    """saved dict + screens [(key, visible_frame)] -> (x, y, vf) or None (use default)."""
    try:
        if not saved:
            return None
        for key, vf in screens:
            if str(key) == str(saved["key"]):
                vx, vy, vw, vh = vf
                cx, by = vx + float(saved["fx"]) * vw, vy + float(saved["fy"]) * vh
                if not (vx - 1 <= cx <= vx + vw + 1 and vy - 1 <= by <= vy + vh + 1):
                    return None  # off-screen
                x, y = clamp_xy(cx - w / 2.0, by, vf, w, h)
                return x, y, vf
    except (KeyError, TypeError, ValueError):
        pass
    return None


def load(path: Path):
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def save(path: Path, saved) -> None:
    p = Path(path)
    try:
        if saved is None:
            p.unlink(missing_ok=True)
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(saved))
    except OSError:
        pass
