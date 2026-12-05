"""05.12.2026: profiles on one sub-page, glass class lookup, first-run welcome."""
from src.backend import settings_window as sw
from src.backend import transcript_window as tw


def test_profiles_single_subpage_and_prompt_first():
    html = sw.build_html({"t": {}})
    assert 'id="prof-open"' in html and 'id="profpage"' in html
    assert 'id="pcanvas"' not in html
    # the save payload still reads tone/banned/examples from the folded "Ще" fields
    assert "pc.about" in html and "pc.more2" in html
    assert "enhance: (lvl.value || anyAdv)" in html
    assert "(enh0 && enh0.level)" in html


def test_glass_class_taken_when_present(monkeypatch):
    import sys, types

    fake = types.SimpleNamespace(lookUpClass=lambda n: ("cls", n))
    monkeypatch.setitem(sys.modules, "objc", fake)
    assert tw._glass_effect_class() == ("cls", "NSGlassEffectView")
    def boom(n):
        raise LookupError(n)
    monkeypatch.setitem(sys.modules, "objc", types.SimpleNamespace(lookUpClass=boom))
    assert tw._glass_effect_class() is None


def test_first_run_pending_follows_flag(tmp_path, monkeypatch):
    import src.paths as paths

    monkeypatch.setattr(paths, "_DATA", tmp_path)
    assert sw.first_run_pending() is True
    sw.onboarding_save(seen=True, dismissed=True)
    assert sw.first_run_pending() is False


def test_onboarding_try_is_step3():
    sw._OB_LIVE.update(step=3, win=object())
    assert sw.onboarding_try_active()
    sw._OB_LIVE.update(step=2, win=object())
    assert not sw.onboarding_try_active()
    sw._OB_LIVE.update(step=0, win=None)
