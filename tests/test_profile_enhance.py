from src import config, profiles
from src.profiles import (
    cap_level,
    enhance_plan,
    model_size_b,
    normalize_enhance,
    upsert_profile,
    validate_profile,
)

BASE = {"name": "Я", "language": "uk", "prompt": "Кобзар, Писар", "style_prompt": "Пиши коротко."}


def prof(**enh):
    return [{**BASE, "enhance": enh}]


def test_old_profile_has_no_enhance_and_roundtrips():
    v = validate_profile(dict(BASE))
    assert v == BASE and "enhance" not in v


def test_old_profile_uses_global_behaviour():
    plan = enhance_plan([dict(BASE)], ["Я"], "uk", "custom", "gemma3:4b")
    assert plan["source"] == "global"
    assert plan["level"] == "rewrite"
    assert "Пиши коротко." in plan["style"]
    assert plan["example"] == profiles.style_example("custom")


def test_profile_block_wins_over_global():
    ps = prof(level="rewrite", tone="casual", glossary=["Кобзар"], banned=["шо"],
              examples=[{"in": "а", "out": "б"}, {"in": "в", "out": "г"}])
    plan = enhance_plan(ps, ["Я"], "uk", "business", "gemma3:4b")
    assert plan["source"] == "profile" and plan["level"] == "rewrite"
    assert "Кобзар" in plan["style"] and "шо" in plan["style"] and "розмовний" in plan["style"]
    assert plan["example"] == [("а", "б"), ("в", "г")]


def test_inactive_profile_ignored():
    assert enhance_plan(prof(level="punct"), [], "uk", "custom", "m")["source"] == "global"
    assert enhance_plan(prof(level="punct"), ["Я"], "en", "custom", "m")["source"] == "global"


def test_small_model_capped():
    assert model_size_b("gemma3:1b") == 1.0
    assert model_size_b("gemma3:270m") == 0.27
    assert model_size_b("qwen3:4b") == 4.0
    assert model_size_b("mamaylm") is None
    assert cap_level("rewrite", "gemma3:1b") == "clean"
    assert cap_level("punct", "gemma3:1b") == "punct"
    assert cap_level("rewrite", "gemma3:4b") == "rewrite"
    assert cap_level("rewrite", "unknown-model") == "rewrite"
    plan = enhance_plan(prof(level="rewrite"), ["Я"], "uk", "custom", "gemma3:1b")
    assert plan["level"] == config.ENHANCE_SMALL_MODEL_MAX_LEVEL


def test_normalize_limits_and_garbage():
    assert normalize_enhance(None) is None and normalize_enhance("x") is None
    n = normalize_enhance({"level": "bogus", "examples": [{"in": str(i), "out": "o"} for i in range(6)] + ["x", {"in": "", "out": "y"}]})
    assert n["level"] == "clean" and len(n["examples"]) == 3


def test_validate_keeps_enhance():
    v = validate_profile({**BASE, "enhance": {"level": "punct", "banned": ["x"]}})
    assert v["enhance"]["level"] == "punct" and v["enhance"]["banned"] == ["x"]


def test_edit_without_field_keeps_existing_enhance():
    ps = prof(level="punct")
    out, err = upsert_profile(ps, "Я", "uk", "новий prompt", original_name="Я")
    assert err is None and out[0]["enhance"]["level"] == "punct"
    out, err = upsert_profile(ps, "Я", "uk", "p", original_name="Я", enhance={"level": "rewrite"})
    assert out[0]["enhance"]["level"] == "rewrite"


def test_punct_level_prompt_forbids_word_changes():
    plan = enhance_plan(prof(level="punct", tone="business"), ["Я"], "uk", "custom", "gemma3:4b")
    assert "лише пунктуацію" in plan["style"] and "Тон" not in plan["style"]
