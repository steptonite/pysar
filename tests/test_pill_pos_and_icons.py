from pathlib import Path

from src import pill_pos
from src.config import STATUS_ICON_FILES

VF = (0.0, 0.0, 1440.0, 860.0)
SCR = [("1", VF), ("2", (1440.0, 0.0, 1920.0, 1080.0))]


def test_roundtrip_same_spot():
    s = pill_pos.to_saved(300, 120, 200, 44, VF, "1")
    x, y, _ = pill_pos.resolve(s, SCR, 200, 44)
    assert (round(x), round(y)) == (300, 120)


def test_unknown_screen_default():
    s = pill_pos.to_saved(300, 120, 200, 44, VF, "9")
    assert pill_pos.resolve(s, SCR, 200, 44) is None
    assert pill_pos.resolve(None, SCR, 200, 44) is None
    assert pill_pos.resolve({"key": "1"}, SCR, 200, 44) is None


def test_offscreen_default_and_clamp():
    assert pill_pos.resolve({"key": "1", "fx": 3.0, "fy": 0.1}, SCR, 200, 44) is None
    x, y = pill_pos.clamp_xy(1400, 840, VF, 200, 44)
    assert x == 1240 and y == 816


def test_wider_pill_clamped_inside():
    s = pill_pos.to_saved(0, 10, 150, 44, VF, "1")  # centre near left edge
    x, _, _ = pill_pos.resolve(s, SCR, 400, 44)
    assert x >= 0


def test_save_load_reset(tmp_path: Path):
    f = tmp_path / "sub" / "p.json"
    pill_pos.save(f, {"key": "1", "fx": 0.5, "fy": 0.1})
    assert pill_pos.load(f)["fx"] == 0.5
    pill_pos.save(f, None)
    assert pill_pos.load(f) is None
    f.write_text("{bad")
    assert pill_pos.load(f) is None


def test_every_state_icon_exists_and_no_emoji_fallback():
    d = Path(__file__).resolve().parents[1] / "src" / "backend" / "status_icons"
    for name in set(STATUS_ICON_FILES.values()):
        assert (d / f"{name}.png").exists() and (d / f"{name}@2x.png").exists()
