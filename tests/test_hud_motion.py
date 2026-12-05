"""Pure motion maths of the pill (etap 1b): no AppKit panel needed."""
from pysar.backend import _hud


def test_spring_endpoints_and_overshoot():
    assert _hud.spring(0.0) == 0.0
    assert _hud.spring(1.0) == 1.0
    assert max(_hud.spring(i / 100) for i in range(101)) < 1.12  # overshoot on a .92->1 scale is <1% of size


def test_ease_out_monotonic():
    v = [_hud.ease_out(i / 20) for i in range(21)]
    assert v == sorted(v) and v[0] == 0.0 and v[-1] == 1.0


def test_bars_fast_attack_slow_decay():
    up = _hud.smooth_bars([0.0], [1.0])[0]
    down = 1.0 - _hud.smooth_bars([1.0], [0.0])[0]
    assert up > down * 3  # rises much faster than it falls
    x = [1.0]
    for _ in range(60):
        x = _hud.smooth_bars(x, [0.0])
    assert x[0] < 0.01  # and still settles


def test_ring_is_smooth_and_clamped():
    assert _hud.ring_value(1.0, 0.0) == 1.0
    assert abs(_hud.ring_value(1.0, 2.5) - 0.5) < 1e-9
    assert _hud.ring_value(0.2, 9.0) == 0.0
