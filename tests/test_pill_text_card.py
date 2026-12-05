from src.pill import CLICKABLE_STATES, PillState, live_tail, pill_model


def test_live_tail_trims_from_start_on_word():
    t = " ".join(f"слово{i}" for i in range(40))
    r = live_tail(t, 60)
    assert r.startswith("…") and r.endswith("слово39") and len(r) <= 62
    assert live_tail("коротко") == "коротко"
    assert live_tail("") == ""


def test_listening_live_becomes_two_row_card():
    m = pill_model(PillState.LISTENING, "uk", live="привіт світе")
    assert m["layout"] == "card" and m["rows"][1][0][0] == "live"
    assert pill_model(PillState.LISTENING, "uk")["layout"] == "pill"


def test_textcard_has_buttons_close_and_is_clickable():
    m = pill_model(PillState.TEXTCARD, "uk", text="Вигаданий текст для картки")
    flat = [e for r in m["rows"] for e in r]
    acts = {e[1] for e in flat if e[0] == "button"}
    assert acts == {"copy", "paste_again"} and any(e[0] == "close" for e in flat)
    assert PillState.TEXTCARD in CLICKABLE_STATES


def test_inserted_fly_only_when_given():
    flat = lambda m: [e[0] for r in m["rows"] for e in r]  # noqa: E731
    assert "fly" in flat(pill_model(PillState.INSERTED, "uk", fly="текст"))
    assert "fly" not in flat(pill_model(PillState.INSERTED, "uk"))


def test_i18n_new_keys_both_langs():
    from src.i18n import t
    for k in ("pill.paste", "pill.close", "pill.textReady", "pill.textReadySub"):
        assert t("uk", k) != k and t("en", k) != k
