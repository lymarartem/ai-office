"""Правила дизайна и расчёты вокруг них (v24)."""
import pytest

from office import design  # noqa: F401
from office.browsercheck import design_problems
from office.design import (contrast_ratio, hex_colors, needed_ratio, norm_hex, palette,
                           review_prompt, rules_block)


def test_black_on_white_is_21_to_1_and_same_color_is_1_to_1():
    assert contrast_ratio((0, 0, 0), (255, 255, 255)) == pytest.approx(21.0)
    assert contrast_ratio((10, 20, 30), (10, 20, 30)) == pytest.approx(1.0)


def test_contrast_is_symmetric():
    a, b = (30, 60, 90), (240, 230, 220)
    assert contrast_ratio(a, b) == pytest.approx(contrast_ratio(b, a))


def test_known_grey_on_white_sits_right_at_the_threshold():
    # #767676 на белом — классическая граница 4.5:1 (чуть выше), #777777 — чуть ниже
    assert contrast_ratio((0x76, 0x76, 0x76), (255, 255, 255)) >= 4.5
    assert contrast_ratio((0x78, 0x78, 0x78), (255, 255, 255)) < 4.5


@pytest.mark.parametrize("size,weight,need", [
    (16, 400, 4.5), (23.9, 400, 4.5), (24, 400, 3.0), (18.66, 700, 3.0),
    (18.66, 400, 4.5), (18, 700, 4.5)])
def test_large_text_needs_less_contrast(size, weight, need):
    assert needed_ratio(size, weight) == need


def test_hex_parsing_normalises_and_skips_entities():
    assert hex_colors("a{color:#ABC;b:#1d1b19}") == ["#aabbcc", "#1d1b19"]
    assert hex_colors("&#123456; и #xyz и #12345") == []
    assert norm_hex("#FFF") == "#ffffff"


def test_palette_always_allows_white_and_black():
    assert palette("- a: #faf7f2") == {"#faf7f2", "#ffffff", "#000000"}


def test_the_agent_gets_concrete_design_rules_not_wishes():
    text = rules_block()
    for token in ("4.5:1", "44×44", ":focus-visible", "DESIGN.md", "переменные CSS",
                  "шкала", "hero", "prefers-reduced-motion", "#rrggbb"):
        assert token in text, token


def test_design_rules_do_not_invite_inventing_facts():
    low = rules_block().lower()
    assert "только если они есть в брифе" in low
    assert "не повод копировать чужую вёрстку" in low


def test_review_prompt_lists_shots_and_forbids_touching_facts():
    text = review_prompt(["/w/shots/a-1/phone.png", "/w/shots/a-1/desktop.png"])
    assert "/w/shots/a-1/phone.png" in text and "/w/shots/a-1/desktop.png" in text
    for must in ("не больше пяти", "BRIEF.md и DESIGN.md не меняй", "тексты, цены",
                 "Правки по дизайну:"):
        assert must in text, must
    assert "Автопроверка" not in text


def test_review_prompt_carries_findings_when_given():
    text = review_prompt(["x.png"], "- слабый контраст")
    assert "слабый контраст" in text and "Автопроверка сайта не прошла" in text
    assert "brightness()" in text, "подсказка, как не плодить новые оттенки"


# ── дизайн в браузере (v24) ────────────────────────────────────────────────



def _text(size=16, fg=(29, 27, 25), bg=(250, 247, 242), weight=400, sel="p", t="Текст"):
    return {"sel": sel, "t": t, "size": size, "weight": weight, "fg": list(fg), "bg": list(bg)}


def test_phone_flags_small_text_and_tiny_buttons():
    data = {"text": [_text(size=12)], "taps": [{"sel": "a.btn", "t": "Заказать", "w": 120, "h": 30}]}
    out = design_problems(data, "index.html", "телефон", phone=True)
    assert any("мелкий текст" in p and "12 px" in p for p in out)
    assert any("кнопки меньше 40 px" in p and "120×30" in p for p in out)


def test_phone_is_fine_with_16px_text_and_44px_buttons():
    data = {"text": [_text()], "taps": [{"sel": "a", "t": "ok", "w": 200, "h": 44}]}
    assert design_problems(data, "index.html", "телефон", phone=True) == []


def test_text_and_taps_are_judged_on_the_phone_only():
    data = {"text": [_text(size=12)], "taps": [{"sel": "a", "t": "ok", "w": 10, "h": 10}]}
    assert design_problems(data, "index.html", "компьютер", phone=False) == []


def test_desktop_flags_weak_contrast_and_phone_does_not_repeat_it():
    weak = _text(fg=(170, 170, 170), bg=(255, 255, 255))
    out = design_problems({"text": [weak], "taps": []}, "index.html", "компьютер", phone=False)
    assert any("слабый контраст" in p and "2." in p for p in out)
    assert design_problems({"text": [weak], "taps": []}, "index.html", "телефон", phone=True) == []


def test_large_text_gets_the_lower_threshold():
    grey = (130, 130, 130)  # около 3.9:1 на белом
    big = _text(size=32, fg=grey, bg=(255, 255, 255))
    small = _text(size=16, fg=grey, bg=(255, 255, 255))
    assert design_problems({"text": [big]}, "i.html", "компьютер", phone=False) == []
    assert design_problems({"text": [small]}, "i.html", "компьютер", phone=False)


def test_unknown_background_is_not_judged():
    img = {"sel": "h1", "t": "Привет", "size": 16, "weight": 400, "fg": [255, 255, 255], "bg": None}
    assert design_problems({"text": [img]}, "i.html", "компьютер", phone=False) == []


def test_examples_are_cut_to_three_and_the_count_is_honest():
    data = {"text": [_text(size=10, sel=f"p{i}") for i in range(7)], "taps": []}
    (line,) = design_problems(data, "i.html", "телефон", phone=True)
    assert "7 мест" in line and "p2" in line and "p3" not in line




def test_design_rules_are_guidance_and_not_acceptance_items():
    """Живой прогон: правило «заголовок объясняет, что это» столкнулось с «тексты не
    меняй», агент записал его незакрытым пунктом, и Merge встал."""
    text = rules_block()
    assert "ориентиры, а не пункты приёмки" in text
    assert "Незакрытым пунктом [ ] такое не отмечай" in text
    assert "тексты" in text.split("ориентиры")[1][:300]


def test_the_agent_reads_the_interface_rules():
    text = rules_block()
    for must in ("transition: all", "prefers-reduced-motion", "view-timeline", "width и height", "1.5 МБ"):
        assert must in text


def test_production_prompt_mentions_privacy_and_trackers():
    from office.worker import mode_rule
    for mode in ("STAGING", "PRODUCTION"):
        text = mode_rule(mode)
        assert "политики конфиденциальности" in text and "cookies" in text
    assert mode_rule("DEMO") == ""


def test_design_rule_mentions_the_forbidden_section():
    from office import design
    assert "## Запрещено" in design.rules_block() and "Самому раздел не выдумывай" in design.rules_block()
