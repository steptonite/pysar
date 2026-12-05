"""Click-vs-drag logic of the pill (pure, no AppKit; unit-tested).

A press on a button that is released nearly where it began is a click and goes
to the button; a press on the background that moves is a window drag."""

from __future__ import annotations

DRAG_THRESHOLD = 3.0  # points of travel before a press becomes a drag
HIT_SLOP = 3.0  # forgiving margin around a button


def hit_test(hits, x: float, y: float, slop: float = HIT_SLOP):
    """Action id of the button under (x, y), else None. Inside beats slop."""
    best, best_d = None, None
    for (hx, hy, hw, hh), action in hits:
        dx = max(hx - x, 0.0, x - (hx + hw))
        dy = max(hy - y, 0.0, y - (hy + hh))
        if dx > slop or dy > slop:
            continue
        d = dx + dy
        if best_d is None or d < best_d:
            best, best_d = action, d
    return best


class Gesture:
    """down() -> move()* -> up() returns ("click", action) | ("drag", None) |
    ("reset", None) | ("none", None)."""

    def __init__(self):
        self.action = None
        self.start = None
        self.moved = False
        self.double = False
        self.active = False

    def down(self, hits, x, y, click_count: int = 1) -> None:
        self.action = hit_test(hits, x, y)
        self.start = (x, y)
        self.moved = False
        self.double = click_count >= 2 and self.action is None
        self.active = True

    def move(self, x, y) -> bool:
        """True when this press is (now) a drag of the background."""
        if not self.active or self.start is None:
            return False
        if not self.moved and (abs(x - self.start[0]) >= DRAG_THRESHOLD or abs(y - self.start[1]) >= DRAG_THRESHOLD):
            self.moved = True
        return self.moved and self.action is None

    def up(self, hits, x, y):
        if not self.active:
            return ("none", None)
        self.active = False
        if self.action is not None:
            if not self.moved or hit_test(hits, x, y) == self.action:
                return ("click", self.action)
            return ("none", None)
        if self.moved:
            return ("drag", None)
        if self.double:
            return ("reset", None)
        return ("none", None)
