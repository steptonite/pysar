"""Code-level safety net for the LLM enhance step (04.12.2026).

Small local models (gemma3:1b measured) drop negations, invent numbers, leak
the system prompt / few-shot example and switch language. A prompt cannot
prevent that reliably, so the result is checked in code and, on any doubt,
the ORIGINAL dictation is pasted instead.

    text, reason = guard_enhance(orig, out, level="clean", leak_sources=[...])
    reason is None  -> `text` is the model output (accepted)
    reason is str   -> `text` is `orig`; reason is a short log tag
"""

from __future__ import annotations

import re

_NEG = re.compile(
    r"\b(не|ні|ніколи|нікому|ніхто|нічого|ніде|нікуди|жоден|жодна|жодне|жодних|без|"
    r"not|never|no|nobody|nothing|none|neither|nor|cannot|"
    r"нет|никогда|никто|ничего)\b|n['’]t\b",
    re.IGNORECASE,
)
# Self-correction markers: the "ні" / "no" in them is not a real negation.
_MARKERS = re.compile(
    r"\b(ні,?\s+(краще|почекай|точніше|стоп)|no,?\s+(wait|sorry|i mean))\b", re.IGNORECASE
)
_NUM = re.compile(r"\d+")
_WORD = re.compile(r"[\w'’]+", re.UNICODE)
_CYR = re.compile(r"[а-яіїєґА-ЯІЇЄҐ]")
_LAT = re.compile(r"[A-Za-z]")

LEAK_NGRAM = 4
# (min, max) output/input length ratio per level.
LENGTH_BOUNDS = {"punct": (0.8, 1.3), "clean": (0.4, 1.6), "rewrite": (0.3, 2.5)}
_MIN_LEN_FOR_RATIO = 12


def count_negations(s: str) -> int:
    return len(_NEG.findall(_MARKERS.sub(" ", s)))


def _words(s: str) -> list[str]:
    return [w.lower().replace("’", "'") for w in _WORD.findall(s)]


def _ngrams(words: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


def _dominant_script(s: str) -> str | None:
    c, l = len(_CYR.findall(s)), len(_LAT.findall(s))
    if c + l < 4:
        return None
    if c >= 0.7 * (c + l):
        return "cyr"
    if l >= 0.7 * (c + l):
        return "lat"
    return "mixed"


def check(orig: str, out: str, level: str = "clean", leak_sources=()) -> str | None:
    """Reason to reject *out*, or None if it is acceptable."""
    if "<<<" in out or ">>>" in out:
        return "markers"
    if count_negations(out) < count_negations(orig):
        return "negation_lost"
    if not set(_NUM.findall(out)) <= set(_NUM.findall(orig)):
        return "new_numbers"
    ow = _words(orig)
    out_grams = _ngrams(_words(out), LEAK_NGRAM)
    if out_grams:
        orig_grams = _ngrams(ow, LEAK_NGRAM)
        for src in leak_sources:
            if src and (out_grams - orig_grams) & _ngrams(_words(src), LEAK_NGRAM):
                return "prompt_leak"
    so, sr = _dominant_script(orig), _dominant_script(out)
    if so in ("cyr", "lat") and sr is not None and sr != so:
        return "language_switch"
    if len(orig.strip()) >= _MIN_LEN_FOR_RATIO:
        lo, hi = LENGTH_BOUNDS.get(level, LENGTH_BOUNDS["clean"])
        ratio = len(out.strip()) / max(1, len(orig.strip()))
        if not lo <= ratio <= hi:
            return "length"
    return None


def guard_enhance(
    orig: str, out: str | None, level: str = "clean", leak_sources=()
) -> tuple[str, str | None]:
    """(text_to_paste, rollback_reason|None). Empty output -> original."""
    if not out or not out.strip():
        return orig, "empty"
    reason = check(orig, out, level, leak_sources)
    return (orig, reason) if reason else (out, None)
