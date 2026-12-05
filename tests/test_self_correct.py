import pytest

from src.self_correct import apply_self_corrections as fix


@pytest.mark.parametrize(
    "src,want",
    [
        ("зустріч о третій ні краще о четвертій тридцять в кімнаті сім", "зустріч о четвертій тридцять в кімнаті сім"),
        ("нам треба 125 штук ні почекай 150 штук до 1 лютого", "нам треба 150 штук до 1 лютого"),
        ("прийду у вівторок ой тобто в середу", "прийду в середу"),
        ("давай у понеділок, ні краще у вівторок", "давай у вівторок"),
        ("зустрінемось о 5 ні, краще о 6", "зустрінемось о 6"),
        ("see you on Monday, no wait, Tuesday", "see you on Tuesday"),
        ("it costs 20 dollars I mean 30 dollars total", "it costs 30 dollars total"),
        ("це буде першого вірніше другого березня", "це буде другого березня"),
        ("зробимо двадцять ні краще тридцять", "зробимо тридцять"),
    ],
)
def test_reliable_templates(src, want):
    assert fix(src) == want


@pytest.mark.parametrize(
    "src",
    [
        "so um I think we should not ship this on Friday actually let's say Monday because the tests aren't done",
        "я думаю що це краще ніж було",  # no marker
        "він сказав ні краще не йти туди",  # no same-class pair
        "ні, краще завтра",  # nothing on the left
        "треба купити молоко. Ні краще хліб",  # sentence boundary, words not a class
        "I actually like Monday",
        "купи 5 яблук ні краще груш",  # unit swap is not same-class -> untouched
        "це точніше описує проблему",
        "",
    ],
)
def test_doubtful_untouched(src):
    assert fix(src) == src


def test_keeps_real_negation():
    out = fix("я не прийду в понеділок ні краще у вівторок")
    assert out == "я не прийду у вівторок"
    assert "не" in out


def test_idempotent():
    s = "зустріч о третій ні краще о четвертій"
    assert fix(fix(s)) == fix(s)
