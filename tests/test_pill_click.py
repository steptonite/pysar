from src.pill_click import Gesture, hit_test

HITS = [((10, 5, 60, 28), "copy"), ((80, 5, 60, 28), "paste_again")]


def test_click_no_move_hits_button():
    g = Gesture(); g.down(HITS, 20, 15)
    assert g.up(HITS, 20, 15) == ("click", "copy")


def test_tiny_jitter_still_click():
    g = Gesture(); g.down(HITS, 90, 15)
    assert not g.move(91, 16)
    assert g.up(HITS, 91, 16) == ("click", "paste_again")


def test_background_drag():
    g = Gesture(); g.down(HITS, 200, 15)
    assert g.move(210, 15)
    assert g.up(HITS, 210, 15) == ("drag", None)


def test_button_press_never_drags():
    g = Gesture(); g.down(HITS, 20, 15)
    assert not g.move(60, 15)
    assert g.up(HITS, 60, 15) == ("click", "copy")


def test_button_dragged_off_cancels():
    g = Gesture(); g.down(HITS, 20, 15)
    g.move(300, 15)
    assert g.up(HITS, 300, 15) == ("none", None)


def test_slop_and_double_click_reset():
    assert hit_test(HITS, 8, 3) == "copy"
    assert hit_test(HITS, 150, 15) is None
    g = Gesture(); g.down(HITS, 200, 15, 2)
    assert g.up(HITS, 200, 15) == ("reset", None)
