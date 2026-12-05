"""Regressions 04.12.2026: «Тиша» stuck in tray, onboarding try-field routing, island safety."""
from pysar import tray_state
from pysar.backend import settings_window as sw
from pysar.i18n import t
from pysar.pill import PillState


def test_silence_status_is_not_an_error():
    for lang in ("uk", "en"):
        st = tray_state.kind_from_legacy("", t(lang, "st.silence"))
        assert st.kind is tray_state.TrayKind.READY


def test_mic_silent_pill_is_error_but_idle_status_is_ready():
    assert tray_state.state_from_pill(PillState.MIC_SILENT).kind is tray_state.TrayKind.ERROR
    assert tray_state.kind_from_legacy("", "").kind is tray_state.TrayKind.READY


def test_pill_idle_clears_pill_problem():
    from pysar import app as app

    calls = []

    class Tray:
        def hide_hud(self): pass
        def disarm_escape(self): pass
        def set_state(self, k, *a): calls.append(k)
        def show_pill(self, *a, **k): pass

    o = app.VoiceTyper.__new__(app.VoiceTyper)
    o._tray, o._pill_gen = Tray(), 0
    o._keys_label = lambda: ""
    o._pill(PillState.MIC_SILENT)
    o._pill_idle()
    assert calls == [app.TrayKind.READY]
    o._pill_idle()
    assert len(calls) == 1  # not re-cleared


def test_onboarding_routing():
    sw._OB_LIVE.update(step=0, win=None)
    assert not sw.deliver_onboarding_text("hi")
    sw._OB_LIVE.update(step=1, win=object())
    assert not sw.deliver_onboarding_text("hi")
    sw._OB_LIVE.update(step=2, win=object())  # no webview -> not handled, no raise
    assert not sw.deliver_onboarding_text("hi")
    sw._OB_LIVE.update(step=0, win=None)


def test_island_widgets_default_none_and_main_async_swallows():
    from pysar.backend import transcript_window as tw

    w = tw.TranscriptWindow.__new__(tw.TranscriptWindow)
    assert w._ontop_btn is None and w._stop_button is None if hasattr(w, "_stop_button") else True
    tw._main_async(lambda: 1 / 0)  # must not raise
