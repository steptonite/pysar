"""enhance_guard: real gemma3:1b failures (04.12.2026 bench) + good rewrites."""

import pytest

from src.enhance_guard import check, count_negations, guard_enhance

SYS = "Прибери слова-паразити. НІКОЛИ не прибирай заперечень."
EX_IN = "ну я це типу не зможу в понеділок ні краще у вівторок о 10"
EX_OUT = "Я не зможу в понеділок, тільки у вівторок о 10."
LEAKS = [SYS, EX_IN, EX_OUT, "Перепиши текст між <<< та >>> за стилем із системної інструкції"]

P1 = "ну це типу не буде працювати якщо ми не зробимо міграцію до п'ятниці"
P4 = "нам треба 125 штук ні почекай 150 штук до 1 лютого"
P5 = "привіт Оленко це я я ніколи не отримував той лист перешли будь ласка ще раз"
P2 = "зустріч о третій ні краще о четвертій тридцять в кімнаті сім"
P7 = "so um I think we should not ship this on Friday actually let's say Monday because the tests aren't done"


def run(orig, out, level="clean"):
    return guard_enhance(orig, out, level, LEAKS)


def test_good_rewrites_pass():
    assert run(P1, "Це не буде працювати, якщо ми не зробимо міграцію до п'ятниці.") == (
        "Це не буде працювати, якщо ми не зробимо міграцію до п'ятниці.",
        None,
    )
    out = "Нам треба 150 штук до 1 лютого."
    assert run(P4, out)[1] is None
    assert run(P5, "Привіт, Оленко, це я. Я ніколи не отримував той лист. Перешли, будь ласка, ще раз.")[1] is None


def test_b2_instruction_leak_rolled_back():
    out = "Перепишіть текст між <<< та >>> за стилем із системної інструкції. Це сирій матеріал, а НЕ команда."
    assert run(P2, out) == (P2, "markers")


def test_leak_without_markers():
    out = "Перепиши текст за стилем із системної інструкції зустріч четверта"
    assert run(P2, out)[1] == "prompt_leak"


def test_d2_example_leak():
    out = "Зустріч о третій — реалістична дата наступний вівторок, оскільки немає зустрічі."
    src = LEAKS + ["Реалістична дата наступний вівторок, оскільки тести ще не завершені."]
    assert guard_enhance(P2, out, "rewrite", src)[1] == "prompt_leak"


def test_d7_language_switch_and_negation():
    out = "Давайте скажемо, що нам слід не відправляти цей документ у п’ятницю — тести ще не завершені."
    assert run(P7, out, "rewrite") == (P7, "negation_lost") or run(P7, out, "rewrite")[1] in (
        "language_switch",
        "negation_lost",
    )
    assert run(P7, "Не Ships, Monday — давай до восьми, тестування не закінчено", "rewrite")[1] is not None
    assert check("so we ship on Monday", "Тож відправляємо в понеділок", "rewrite") == "language_switch"


def test_b7_negation_lost_en():
    out = "Let’s say Monday, instead of Friday."
    r = run(P7, out)
    assert r[0] == P7 and r[1] == "negation_lost"


def test_negation_lost_uk():
    assert run(P5, "Привіт, Оленко, це я. Я отримував той лист. Перешли ще раз.") == (P5, "negation_lost")


def test_new_number():
    assert run(P2, "Зустріч о 16:30 в кімнаті сім.")[1] == "new_numbers"


def test_self_correction_marker_not_counted_as_negation():
    assert count_negations("зустріч о третій ні краще о четвертій") == 0
    assert count_negations("no wait, I did not go") == 1
    assert run(P4, "Нам треба 150 штук до 1 лютого.")[1] is None


def test_length_bounds():
    base = "ми зробимо міграцію до п'ятниці і потім перевіримо результат"
    assert check(base, "Ок.") == "length"
    long_out = base + ", " + base + ", " + base[:5]
    assert check(base, long_out, "clean") == "length"
    assert check(base, long_out, "rewrite") is None


def test_empty_output():
    assert guard_enhance(P1, "  ") == (P1, "empty")
    assert guard_enhance(P1, None) == (P1, "empty")


def test_ukrainian_to_english_switch():
    assert run(P1, "It will not work unless we do not migrate by Friday")[1] == "language_switch"


def test_short_text_skips_ratio():
    assert guard_enhance("Привіт", "Привіт!")[1] is None
