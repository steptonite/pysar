"""Rule-based speech self-correction, applied BEFORE any LLM (04.12.2026).

«зустріч о третій ні краще о четвертій» -> «зустріч о четвертій».
Only reliable templates are rewritten: the word/number before the marker and
the one after it must belong to the same class (number, weekday, month, or
"number + same unit"). Anything doubtful is left untouched — the LLM or the
user's verbatim text wins over a wrong guess.
"""

from __future__ import annotations

import re

_WORD = re.compile(r"[\w'’]+", re.UNICODE)

# Markers (uk/en). "actually" / "I mean" are ambiguous on their own, but the
# same-class requirement below makes them safe: they only fire between two
# numbers / weekdays / months.
_MARKER = re.compile(
    r"\b(?:"
    r"ні[,.]?\s+(?:краще|почекай|почекайте|точніше|стоп|тобто|вірніше)"
    r"|ой[,.]?\s+тобто|ой[,.]?\s+ні"
    r"|вірніше|точніше|тобто\s+ні"
    r"|no[,.]?\s+wait|no[,.]?\s+sorry|wait[,.]?\s+no"
    r"|(?:sorry[,.]?\s+)?i\s+mean|or\s+rather|actually"
    r")\b",
    re.IGNORECASE,
)

_NUM_UK_CARD = (
    r"нуль|один|одна|одну|одне|дві|два|три|чотири|п'ять|шість|сім|вісім|дев'ять|десять|"
    r"одинадцять|дванадцять|тринадцять|чотирнадцять|п'ятнадцять|шістнадцять|сімнадцять|"
    r"вісімнадцять|дев'ятнадцять|двадцять|тридцять|сорок|п'ятдесят|шістдесят|сімдесят|"
    r"вісімдесят|дев'яносто|сто|двісті|триста|чотириста|п'ятсот|тисяча|тисячі|тисяч"
)
_NUM_UK_ORD = (
    r"(?:перш|друг|трет|четверт|п'ят|шост|сьом|восьм|дев'ят|десят|одинадцят|дванадцят)"
    r"(?:ий|а|е|і|ої|ій|ого|ому|им|ою|ую|их|ім|ьою|ього|ьому|я|є|ьої)"
)
_NUM_EN = (
    r"zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    r"fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|"
    r"sixty|seventy|eighty|ninety|hundred|thousand|first|second|third|fourth|fifth|"
    r"sixth|seventh|eighth|ninth|tenth"
)
_CLASSES = {
    "num": re.compile(
        rf"^(?:\d+(?:[.,:]\d+)?|{_NUM_UK_CARD}|{_NUM_UK_ORD}|{_NUM_EN})$", re.IGNORECASE
    ),
    "day": re.compile(
        r"^(?:понеділ(?:ок|ка|ку|ку)|вівтор(?:ок|ка|ку)|серед(?:а|у|и|і)|четвер(?:г|га|гу)?|"
        r"п'ятниц(?:я|ю|і|і)|субот(?:а|у|и|і)|неділ(?:я|ю|і)|"
        r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)$",
        re.IGNORECASE,
    ),
    "month": re.compile(
        r"^(?:січ(?:ень|ня)|лют(?:ий|ого)|берез(?:ень|ня)|квіт(?:ень|ня)|трав(?:ень|ня)|"
        r"черв(?:ень|ня)|лип(?:ень|ня)|серп(?:ень|ня)|верес(?:ень|ня)|жовт(?:ень|ня)|"
        r"листопад(?:а)?|груд(?:ень|ня)|january|february|march|april|may|june|july|"
        r"august|september|october|november|december)$",
        re.IGNORECASE,
    ),
}
_PREPS = frozenset("о об на в у до по з із с at on in by to for from".split())
_GAP = re.compile(r"^[\s,.\-–—]*$")
_GAP_NO_DOT = re.compile(r"^[\s,\-–—]*$")


def _norm(w: str) -> str:
    return w.lower().replace("’", "'")


def _cls(w: str) -> str | None:
    w = _norm(w)
    for name, rx in _CLASSES.items():
        if rx.match(w):
            return name
    return None


def _fix_once(text: str) -> str | None:
    """One replacement, or None when nothing reliable is found."""
    words = [(m.start(), m.end(), _norm(m.group())) for m in _WORD.finditer(text)]
    for mk in _MARKER.finditer(text):
        left = [w for w in words if w[1] <= mk.start()]
        right = [w for w in words if w[0] >= mk.end()]
        if not left or not right:
            continue
        if not _GAP_NO_DOT.match(text[left[-1][1] : mk.start()]):
            continue
        if not _GAP_NO_DOT.match(text[mk.end() : right[0][0]]):
            continue

        # right side: optional preposition, then a run of one class
        ri = 0
        rprep = None
        if right[0][2] in _PREPS and len(right) > 1:
            rprep = right[0]
            ri = 1
        rcls = _cls(right[ri][2])
        unit = None
        li = len(left) - 1
        lcls = _cls(left[li][2])
        if lcls is None and li >= 1 and _cls(left[li - 1][2]) == "num":
            unit = left[li]  # «125 штук»: number + unit
            li -= 1
            lcls = "num"
        if rcls is None or lcls != rcls:
            continue
        rend = ri
        while rend + 1 < len(right) and _cls(right[rend + 1][2]) == rcls:
            if not _GAP_NO_DOT.match(text[right[rend][1] : right[rend + 1][0]]):
                break
            rend += 1
        if unit is not None:
            if rcls != "num" or rend + 1 >= len(right) or right[rend + 1][2] != unit[2]:
                continue  # the unit must repeat, otherwise it is not a plain swap
            rend += 1
        # left run start
        ls = li
        while ls - 1 >= 0 and _cls(left[ls - 1][2]) == lcls:
            if not _GAP_NO_DOT.match(text[left[ls - 1][1] : left[ls][0]]):
                break
            ls -= 1
        lprep = left[ls - 1] if ls >= 1 and left[ls - 1][2] in _PREPS else None
        start = (lprep or left[ls])[0]
        new_start = (rprep or right[ri])[0]
        new = text[new_start : right[rend][1]]
        if lprep and not rprep:
            new = text[lprep[0] : lprep[1]] + " " + new
        return text[:start] + new + text[right[rend][1] :]
    return None


def apply_self_corrections(text: str) -> str:
    """*text* with reliable «X, ні краще Y» corrections applied (else unchanged)."""
    for _ in range(5):
        fixed = _fix_once(text)
        if fixed is None or fixed == text:
            break
        text = fixed
    return text
