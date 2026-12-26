"""Проверка сайта вместо тестов: без неё кнопка Merge для лендинга не появится никогда."""
import sys
from pathlib import Path

import pytest

from office.webcheck import check, main

GOOD = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="Стрижки и окрашивание в центре Осло">
<title>Парикмахерская «Волна»</title><link rel="stylesheet" href="style.css"></head>
<body><h1>Стрижки в Осло</h1><a href="prices.html">Цены</a>
<img src="photo.jpg" alt="Зал" width="640" height="480"></body></html>
"""


def site(tmp_path, pages=None, assets=("style.css", "photo.jpg")):
    pages = pages or {"index.html": GOOD}
    for name, text in pages.items():
        f = tmp_path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    for a in assets:
        (tmp_path / a).write_text("", encoding="utf-8")
    listed = [a for a in assets if a.lower().endswith((".jpg", ".png", ".webp"))]
    if listed:
        (tmp_path / "IMAGES.md").write_text(
            "".join(f"- {a} | снято владельцем | право передано\n" for a in listed),
            encoding="utf-8")
    (tmp_path / "prices.html").write_text(
        GOOD.replace("Парикмахерская «Волна»", "Цены"), encoding="utf-8")
    return tmp_path


def test_good_site_passes(tmp_path):
    assert check(site(tmp_path)) == []


def test_broken_link_is_caught(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace("prices.html", "cenniki.html")})
    assert any("в никуда" in p for p in check(root))


def test_missing_viewport_is_caught(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace(
        '<meta name="viewport" content="width=device-width, initial-scale=1">', "")})
    assert any("viewport" in p for p in check(root))


def test_empty_title_is_caught(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace(
        "<title>Парикмахерская «Волна»</title>", "<title></title>")})
    assert any("title" in p for p in check(root))


def test_leftover_placeholder_is_caught(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace(
        "Стрижки в Осло", "Lorem ipsum dolor sit amet")})
    assert any("заглушка" in p for p in check(root))


def test_duplicate_ids_are_caught(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace(
        "<h1>", '<h1 id="x">').replace("<body>", '<body><div id="x"></div>')})
    assert any("несколько раз" in p for p in check(root))


@pytest.mark.parametrize("url", ["https://vg.no/sport", "mailto:a@b.no", "tel:+4712345678",
                                 "#priser", "data:image/png;base64,AAA"])
def test_external_and_special_links_are_not_checked(tmp_path, url):
    """Внешние адреса и спецсхемы не наше дело — мы проверяем файлы на диске.

    Образцовые домены вроде example.com сюда больше не годятся: они ловятся как
    контакт из примера, и это нарочно. А «#priser» — живой якорь, он проверяется
    отдельной проверкой; голый «#» — не ссылка, а кнопка-пустышка, и о ней
    отдельный тест ниже.
    """
    page = GOOD.replace("prices.html", url)
    if url.startswith("#"):
        page = page.replace("<h1>", f'<h1 id="{url[1:]}">')
    root = site(tmp_path, {"index.html": page})
    assert check(root) == []


def test_empty_project_is_reported(tmp_path):
    assert check(tmp_path) and "нет ни одного .html" in check(tmp_path)[0]


def test_exit_code_tells_the_worker_what_happened(tmp_path, capsys):
    assert main(["webcheck", str(site(tmp_path))]) == 0
    broken = site(tmp_path / "bad", {"index.html": GOOD.replace("prices.html", "no.html")})
    assert main(["webcheck", str(broken)]) == 1
    assert "в никуда" in capsys.readouterr().out


def test_image_without_alt_is_caught(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace('alt="Зал"', "")})
    assert any("без alt" in p for p in check(root))


def test_broken_anchor_is_caught(tmp_path):
    """Ссылка на #раздел, которого нет, — классика, и глазом её не видно."""
    root = site(tmp_path, {"index.html": GOOD.replace(
        '<a href="prices.html">Цены</a>', '<a href="#priser">Цены</a>')})
    assert any("несуществующий раздел" in p for p in check(root))


def test_working_anchor_passes(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace(
        '<a href="prices.html">Цены</a>',
        '<a href="#priser">Цены</a><section id="priser">Цены</section>')})
    assert check(root) == []


# --- Что видно клиенту, а не разработчику ------------------------------------

CAFE = """<!doctype html><html lang="no"><head><meta charset="utf-8">
<title>Kafé Nord</title><meta name="description" content="Kaffe og bakverk i Oslo">
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body><h1>Kafé Nord</h1><img src="logo.png" alt="Logo" width="120" height="40">
<a href="mailto:post@kafenord.no">Skriv</a>
<form action="https://forms.demo.invalid/kaffe"><input name="x"></form></body></html>"""


def _cafe_site(tmp_path, html):
    (tmp_path / "index.html").write_text(html, encoding="utf-8")
    (tmp_path / "logo.png").write_bytes(b"x")
    (tmp_path / "IMAGES.md").write_text("- logo.png | нарисовано владельцем | право его\n",
                                        encoding="utf-8")
    return check(tmp_path)


def test_a_finished_page_raises_nothing(tmp_path):
    """Ложная тревога на готовой странице дороже пропуска: ей перестают верить."""
    assert _cafe_site(tmp_path, CAFE) == []


def test_a_phone_number_from_an_example_is_caught(tmp_path):
    """Худшее, что остаётся на сайте заказчика: всё готово, а телефон чужой."""
    found = _cafe_site(tmp_path, CAFE.replace("<h1>Kafé Nord</h1>",
                                         "<h1>Kafé Nord</h1><p>Ring: +1234567890</p>"))
    assert any("из примера" in p for p in found), found


def test_an_email_from_an_example_is_caught(tmp_path):
    found = _cafe_site(tmp_path, CAFE.replace("post@kafenord.no", "your@email.com"))
    assert any("из примера" in p for p in found), found


def test_buttons_that_lead_nowhere_are_caught(tmp_path):
    """Клиент нажмёт первым делом именно на такую кнопку."""
    found = _cafe_site(tmp_path, CAFE.replace('<a href="mailto:post@kafenord.no">Skriv</a>',
                                         '<a href="#">Skriv</a>'))
    assert any("ничего не произойдёт" in p for p in found), found
    assert any("1 ссылка" in p for p in found), "число и слово не согласованы"


def test_a_form_that_goes_nowhere_is_caught(tmp_path):
    """Форма без action выглядит рабочей и молча теряет заявки."""
    found = _cafe_site(tmp_path, CAFE.replace('<form action="https://forms.demo.invalid/kaffe">', "<form>"))
    assert any("в никуда" in p for p in found), found


def test_a_page_without_a_description_is_caught(tmp_path):
    """Без неё в поиске под ссылкой покажут случайный кусок страницы."""
    found = _cafe_site(tmp_path, CAFE.replace(
        '<meta name="description" content="Kaffe og bakverk i Oslo">', ""))
    assert any("description" in p for p in found), found


def test_a_page_needs_exactly_one_h1(tmp_path):
    none = _cafe_site(tmp_path, CAFE.replace("<h1>Kafé Nord</h1>", "<p>Kafé Nord</p>"))
    assert any("нет <h1>" in p for p in none), none
    two = _cafe_site(tmp_path, CAFE.replace("<h1>Kafé Nord</h1>",
                                       "<h1>Kafé Nord</h1><h1>Meny</h1>"))
    assert any("главный на странице один" in p for p in two), two


# ── магазин (v24) ──────────────────────────────────────────────────────────

import json


def shop(tmp_path, products, brief="Каска М40 | 450 | kaska.jpg\nФляга | 12,5 | flaga.jpg\n",
         assets=("kaska.jpg", "flaga.jpg")):
    root = site(tmp_path)
    for a in assets:
        (root / a).write_text("", encoding="utf-8")
    with (root / "IMAGES.md").open("a", encoding="utf-8") as f:
        f.writelines(f"- {a} | снято владельцем | право передано\n" for a in assets)
    (root / "products.json").write_text(json.dumps(products), encoding="utf-8")
    if brief is not None:
        (root / "BRIEF.md").write_text(brief, encoding="utf-8")
        (root / "DESIGN.md").write_text(DESIGN_OK, encoding="utf-8")
    return root


CONCEPT_OK = ("- mood: тёплый, неспешный, живой\n- hero: крупное фото зала слева, меню справа\n"
              "- audience: соседи, ищут стол на вечер\n- motion: нет\n")
DESIGN_OK = ("Тон: спокойный.\n- bg: #faf7f2\n- text: #1d1b19\n- accent: #c2410c\n"
             + CONCEPT_OK)

GOOD_PRODUCTS = [
    {"id": "k1", "name": "Каска М40", "price": 450, "image": "kaska.jpg",
     "pay_url": "https://pay.example-shop.no/k1"},
    {"id": "f1", "name": "Фляга", "price": 12.5, "image": "flaga.jpg"},
]


def test_a_site_without_products_json_is_not_a_shop(tmp_path):
    assert check(site(tmp_path)) == []


def test_a_good_shop_passes(tmp_path):
    assert check(shop(tmp_path, GOOD_PRODUCTS)) == []


def test_a_price_missing_from_the_brief_is_caught(tmp_path):
    items = [dict(GOOD_PRODUCTS[0], price=999)]
    out = check(shop(tmp_path, items))
    assert any("999" in p and "BRIEF.md" in p for p in out)


def test_a_price_is_not_matched_inside_another_number(tmp_path):
    items = [dict(GOOD_PRODUCTS[0], price=45)]  # в брифе есть 450, но не 45
    assert any("BRIEF.md" in p for p in check(shop(tmp_path, items)))


def test_without_a_brief_prices_are_not_compared(tmp_path):
    assert check(shop(tmp_path, GOOD_PRODUCTS, brief=None)) == []


def test_product_without_name_or_price_is_caught(tmp_path):
    out = check(shop(tmp_path, [{"id": "a", "price": 450}, {"id": "b", "name": "Фляга"}]))
    assert any("без названия" in p for p in out)
    assert any("без цены" in p for p in out)


@pytest.mark.parametrize("bad", [0, -5, "450", True, None])
def test_a_bad_price_is_caught(tmp_path, bad):
    items = [dict(GOOD_PRODUCTS[0], price=bad)]
    assert any("без цены" in p for p in check(shop(tmp_path, items)))


def test_missing_image_and_non_https_links_are_caught(tmp_path):
    items = [dict(GOOD_PRODUCTS[0], image="net.jpg", pay_url="http://pay.test/x"),
             dict(GOOD_PRODUCTS[1], image="http://cdn.test/f.jpg")]
    out = check(shop(tmp_path, items))
    assert any("net.jpg" in p and "нет в проекте" in p for p in out)
    assert any("оплат" in p and "https" in p for p in out)
    assert any("картинка не по https" in p for p in out)


def test_duplicate_ids_and_broken_json_are_caught(tmp_path):
    dup = [dict(GOOD_PRODUCTS[0]), dict(GOOD_PRODUCTS[1], id="k1")]
    assert any("повторяется id" in p for p in check(shop(tmp_path, dup)))
    root = shop(tmp_path / "b", GOOD_PRODUCTS)
    (root / "products.json").write_text("{не json", encoding="utf-8")
    assert any("не читается" in p for p in check(root))


def test_an_empty_catalog_is_caught(tmp_path):
    assert any("нет ни одного товара" in p for p in check(shop(tmp_path, [])))


# ── DESIGN.md (v24) ────────────────────────────────────────────────────────

def designed(tmp_path, design=DESIGN_OK, css="body{background:#faf7f2;color:#1d1b19}",
             brief=True, page=None):
    root = site(tmp_path, {"index.html": page or GOOD})
    (root / "style.css").write_text(css, encoding="utf-8")
    if brief:
        (root / "BRIEF.md").write_text("# Бриф\n", encoding="utf-8")
    if design is not None:
        (root / "DESIGN.md").write_text(design, encoding="utf-8")
    return root


def test_no_brief_and_no_design_is_fine(tmp_path):
    assert check(designed(tmp_path, design=None, brief=False)) == []


def test_a_client_site_without_design_md_is_not_ready(tmp_path):
    out = check(designed(tmp_path, design=None))
    assert any("нет DESIGN.md" in p for p in out)


def test_design_with_a_clean_palette_passes(tmp_path):
    assert check(designed(tmp_path)) == []


def test_design_needs_at_least_two_colors(tmp_path):
    out = check(designed(tmp_path, design="Тон: любой.\n- bg: #faf7f2\n"))
    assert any("записано цветов 1" in p for p in out)
    assert any("записано цветов 0" in p for p in check(designed(tmp_path / "b", design="пусто")))


def test_a_color_outside_the_palette_is_caught_in_css(tmp_path):
    out = check(designed(tmp_path, css="a{color:#ff00aa}\nb{color:#1d1b19}"))
    assert any("style.css" in p and "#ff00aa" in p and "вне палитры" in p for p in out)


def test_an_off_palette_color_is_caught_in_style_blocks_and_attributes(tmp_path):
    page = GOOD.replace("</head>", "<style>h1{color:#123abc}</head>".replace("</head>", "</style></head>"))
    page = page.replace("<h1>", '<h1 style="color: #abcdef">')
    out = check(designed(tmp_path, page=page))
    assert any("index.html" in p and "#123abc" in p and "#abcdef" in p for p in out), out


def test_palette_matching_ignores_case_and_short_form(tmp_path):
    design = "- a: #FAF7F2\n- b: #1D1B19\n- c: #f00\n" + CONCEPT_OK
    css = "a{color:#faf7f2}b{color:#1d1b19}c{color:#FF0000}d{color:#fff}e{color:#000}"
    assert check(designed(tmp_path, design=design, css=css)) == []


def test_html_entities_are_not_taken_for_colors(tmp_path):
    page = GOOD.replace("<h1>", "<h1>&#123456 ")
    assert check(designed(tmp_path, page=page)) == []


def test_off_palette_list_is_cut_after_five(tmp_path):
    css = "".join(f"a{{color:#0{i}0{i}0{i}}}" for i in range(1, 8))
    out = [p for p in check(designed(tmp_path, css=css)) if "вне палитры" in p]
    assert out and out[0].endswith("и др.")


# ── служебные файлы агента (v25) ───────────────────────────────────────────

@pytest.mark.parametrize("name", ["top.tmp", "style.css.bak", "old.orig", "x.rej",
                                  "notes.swp", "debug.log", "index.html~", "sub/inner.tmp", "TOP.TMP"])
def test_agent_scratch_files_are_caught(tmp_path, name):
    root = site(tmp_path)
    f = root / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x", encoding="utf-8")
    out = check(root)
    assert any("служебные файлы" in p and name in p for p in out), out


def test_normal_files_are_not_junk(tmp_path):
    root = site(tmp_path)
    for n in ("logo.svg", "style.css", "robots.txt", "CNAME"):
        (root / n).write_text("x", encoding="utf-8")
    assert not any("служебные" in p for p in check(root))


def test_junk_list_is_cut_after_five(tmp_path):
    root = site(tmp_path)
    for i in range(7):
        (root / f"a{i}.tmp").write_text("x", encoding="utf-8")
    (line,) = [p for p in check(root) if "служебные" in p]
    assert line.count(".tmp") == 5 and line.endswith("(git rm)") and "и др." in line


# ── концепция в DESIGN.md (v29) ────────────────────────────────────────────

PALETTE_ONLY = "Тон: спокойный.\n- bg: #faf7f2\n- text: #1d1b19\n- accent: #c2410c\n"


def test_design_without_a_concept_is_not_ready(tmp_path):
    out = check(designed(tmp_path, design=PALETTE_ONLY))
    assert any("нет концепции" in p and "mood, hero, audience, motion" in p for p in out), out


def test_only_the_missing_concept_fields_are_named(tmp_path):
    design = PALETTE_ONLY + "- mood: тёплый, живой, свой\n- hero: фото зала слева\n"
    out = [p for p in check(designed(tmp_path, design=design)) if "концепц" in p]
    assert len(out) == 1 and out[0].endswith("audience, motion"), out


def test_an_empty_or_tiny_concept_value_does_not_count(tmp_path):
    design = PALETTE_ONLY + "- mood:\n- hero: да\n- audience: гости\n- motion: нет\n"
    out = [p for p in check(designed(tmp_path, design=design)) if "концепц" in p]
    assert len(out) == 1 and out[0].endswith("mood, hero"), out


def test_the_concept_is_read_case_insensitively_and_with_markup(tmp_path):
    from office.design import concept
    got = concept("* Mood: **тёплый и свой**\n- HERO: `фото слева`\n- other: x\n")
    assert got == {"mood": "тёплый и свой", "hero": "фото слева"}


def test_a_complete_concept_passes(tmp_path):
    assert check(designed(tmp_path)) == []


def test_the_rules_tell_the_agent_about_the_concept():
    from office.design import rules_block
    text = rules_block()
    for token in ("- mood:", "- hero:", "- audience:", "- motion:", "допиши их"):
        assert token in text, token


# --- v31: эталон не страница, демо-форма честно названа демо -----------------

def test_reference_folder_is_not_checked_as_a_page(tmp_path):
    """reference/ — материал для агента: его форма и цвета не должны валить сайт."""
    root = site(tmp_path, {"reference/index.html": "<html><form></form></html>"})
    assert check(root) == []


def test_reference_in_the_page_count(tmp_path, capsys):
    root = site(tmp_path, {"reference/index.html": "<html></html>"})
    main(["webcheck.py", str(root)])
    # site() с pages заменяет index.html и кладёт только prices.html: эталон не считается
    assert "Проверка сайта: 1 страница," in capsys.readouterr().out


def test_other_folders_are_still_checked(tmp_path):
    """Исключена именно reference, а не любая вложенная папка."""
    root = site(tmp_path, {"extra/index.html": "<html></html>"})
    assert any("extra/index.html" in p for p in check(root))


def test_a_demo_form_passes_when_the_page_says_demo(tmp_path):
    page = GOOD.replace("</body>", '<p>Demo-skjema</p><form data-demo></form></body>')
    assert check(site(tmp_path, {"index.html": page})) == []


def test_a_demo_form_without_a_word_demo_is_caught(tmp_path):
    page = GOOD.replace("</body>", "<form data-demo></form></body>")
    found = check(site(tmp_path, {"index.html": page}))
    assert any("data-demo" in p for p in found), found


def test_data_demo_does_not_excuse_a_form_with_a_bad_action(tmp_path):
    page = GOOD.replace("</body>", '<p>demo</p><form data-demo action="form.php"></form></body>')
    found = check(site(tmp_path, {"index.html": page}))
    assert any("статический сайт" in p for p in found), found


def test_a_form_without_data_demo_is_still_caught(tmp_path):
    page = GOOD.replace("</body>", "<p>demo</p><form></form></body>")
    assert any("в никуда" in p for p in check(site(tmp_path, {"index.html": page})))


def test_reference_colors_are_not_held_against_the_palette(tmp_path):
    """В эталоне может быть свой оттенок: палитру сверяем только у самого сайта."""
    root = designed(tmp_path, css="a{color:#1d1b19}")
    ref = root / "reference"
    ref.mkdir()
    (ref / "index.html").write_text("<style>p{color:#ff00aa}</style>", encoding="utf-8")
    assert [p for p in check(root) if "вне палитры" in p] == []


# --- v32: откуда картинки ------------------------------------------------------

def _with_images(tmp_path, images_md, files=("a.jpg",)):
    root = site(tmp_path)
    (root / "IMAGES.md").unlink(missing_ok=True)
    for name in files:
        (root / name).write_text("", encoding="utf-8")
    if images_md is not None:
        (root / "IMAGES.md").write_text(images_md, encoding="utf-8")
    return root


def test_an_image_without_a_record_file_is_caught(tmp_path):
    found = check(_with_images(tmp_path, None))
    assert any("нет IMAGES.md" in p for p in found), found


def test_an_image_missing_from_the_record_is_caught(tmp_path):
    root = _with_images(tmp_path, "- photo.jpg | сам снял | моё\n")
    assert any("нет записи про a.jpg" in p for p in check(root)), check(root)


def test_a_recorded_image_passes(tmp_path):
    root = _with_images(tmp_path, "- photo.jpg | сам снял | моё\n- `a.jpg` | снято владельцем | передано\n")
    assert check(root) == []


def test_a_record_without_source_and_right_is_caught(tmp_path):
    root = _with_images(tmp_path, "- photo.jpg | сам снял | моё\n- a.jpg |\n")
    assert any("не указаны источник и право" in p for p in check(root))


@pytest.mark.parametrize("source", ["Google Maps", "google карты", "Google Images", "гугл фото"])
def test_a_photo_from_maps_or_search_is_caught(tmp_path, source):
    root = _with_images(tmp_path, f"- photo.jpg | сам снял | моё\n- a.jpg | {source} | отзыв\n")
    assert any("с карт или из поиска" in p for p in check(root)), source


def test_svg_and_reference_images_need_no_record(tmp_path):
    root = _with_images(tmp_path, "- photo.jpg | сам снял | моё\n", files=("logo.svg",))
    (root / "reference").mkdir()
    (root / "reference" / "shot.png").write_text("", encoding="utf-8")
    assert check(root) == []


def test_image_paths_in_subfolders_are_matched_in_full(tmp_path):
    (tmp_path / "img").mkdir()
    root = _with_images(tmp_path, "- photo.jpg | сам снял | моё\n- a.jpg | сам | моё\n", files=("img/b.jpg",))
    assert any("нет записи про img/b.jpg" in p for p in check(root))


def test_the_agent_is_told_about_images_md():
    from office import design
    assert "IMAGES.md" in design.rules_block() and "Google Карт" in design.rules_block()


# ── v34: режим проекта и паспорт картинок ──────────────────────────────────

from office.webcheck import file_sha256  # noqa: E402


def _demo_site(tmp_path):
    page = GOOD.replace("</body>", '<p>Demo-skjema</p><form data-demo></form></body>')
    return site(tmp_path, {"index.html": page})


def test_demo_form_is_fine_in_demo_mode_only(tmp_path):
    root = _demo_site(tmp_path)
    assert check(root, mode="DEMO") == []
    for mode in ("STAGING", "PRODUCTION"):
        found = check(root, mode=mode)
        assert any("data-demo" in p and mode in p for p in found), (mode, found)


def test_page_cannot_lift_the_lock_by_saying_demo_loudly(tmp_path):
    page = GOOD.replace("</body>", "<p>DEMO demo демо</p><form data-demo></form></body>")
    root = site(tmp_path, {"index.html": page})
    assert any("режиме PRODUCTION" in p for p in check(root, mode="PRODUCTION"))


def test_form_without_action_blocks_in_every_mode_without_the_attribute(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace("</body>", "<form></form></body>")})
    for mode in ("DEMO", "STAGING", "PRODUCTION"):
        assert any("форма без action" in p for p in check(root, mode=mode)), mode


def test_cli_mode_flag_and_unknown_mode(tmp_path, capsys):
    root = _demo_site(tmp_path)
    assert main(["webcheck", str(root), "--mode", "demo"]) == 0
    assert main(["webcheck", str(root), "--mode", "PRODUCTION"]) == 1
    assert main(["webcheck", str(root), "--mode", "live"]) == 2
    assert "неизвестен" in capsys.readouterr().out


def _passport(root, rel="photo.jpg", **over):
    sha = file_sha256(root / rel)
    cells = {"sha256": sha, "автор": "владелец", "дата": "2026-12-12", "ии": "нет"}
    cells.update(over)
    line = f"- {rel} | снято владельцем | право передано"
    for k, v in cells.items():
        if v is not None:
            line += f" | {k}:{v}"
    (root / "IMAGES.md").write_text(line + "\n", encoding="utf-8")
    return sha


def _photo_site(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace(
        "</body>", "<footer>Org.nr 912 345 678</footer></body>")})
    (root / "photo.jpg").write_bytes(b"jpeg-bytes")
    return root


def test_demo_accepts_a_passport_without_sha_but_not_a_wrong_one(tmp_path):
    root = _photo_site(tmp_path)
    (root / "IMAGES.md").write_text("- photo.jpg | снято владельцем | право передано\n",
                                    encoding="utf-8")
    assert check(root, mode="DEMO") == []
    _passport(root, sha256="0" * 64)
    assert any("SHA-256 в записи не совпадает" in p for p in check(root, mode="DEMO"))


def test_replaced_image_makes_the_passport_stale(tmp_path):
    root = _photo_site(tmp_path)
    _passport(root)
    assert check(root, mode="STAGING") == []
    (root / "photo.jpg").write_bytes(b"another picture")
    assert any("не совпадает" in p for p in check(root, mode="STAGING"))


def test_staging_requires_sha_but_not_owner_approval(tmp_path):
    root = _photo_site(tmp_path)
    _passport(root, sha256=None)
    assert any("нет sha256" in p for p in check(root, mode="STAGING"))
    _passport(root)
    assert check(root, mode="STAGING") == []


def test_production_needs_full_passport_and_owner_approval(tmp_path):
    root = _photo_site(tmp_path)
    sha = _passport(root)
    assert any("не подтверждена владельцем" in p for p in check(root, mode="PRODUCTION"))
    assert any("не подтверждена владельцем" in p
               for p in check(root, mode="PRODUCTION", approved={"x" * 64}))
    assert check(root, mode="PRODUCTION", approved={sha}) == []
    for key in ("автор", "дата", "ии"):
        _passport(root, **{key: None})
        found = check(root, mode="PRODUCTION", approved={sha})
        assert any(f"нет поля {key}" in p for p in found), (key, found)


def test_production_ai_flag_must_be_yes_or_no(tmp_path):
    root = _photo_site(tmp_path)
    sha = _passport(root, ии="может быть")
    assert any("«да» или «нет»" in p for p in check(root, mode="PRODUCTION", approved={sha}))
    sha = _passport(root, ии="да")
    assert check(root, mode="PRODUCTION", approved={sha}) == []


def test_owner_approval_is_by_hash_so_a_swapped_file_loses_it(tmp_path):
    root = _photo_site(tmp_path)
    old = _passport(root)
    (root / "photo.jpg").write_bytes(b"swapped")
    new = _passport(root)
    found = check(root, mode="PRODUCTION", approved={old})
    assert new != old and any("не подтверждена владельцем" in p for p in found)


def test_cli_approved_flag(tmp_path):
    root = _photo_site(tmp_path)
    sha = _passport(root)
    assert main(["webcheck", str(root), "--mode", "PRODUCTION"]) == 1
    assert main(["webcheck", str(root), "--mode", "PRODUCTION", "--approved", sha.upper()]) == 0


def test_passport_keys_are_not_mistaken_for_source_and_right(tmp_path):
    root = _photo_site(tmp_path)
    sha = file_sha256(root / "photo.jpg")
    (root / "IMAGES.md").write_text(f"- photo.jpg | sha256:{sha} | автор:я\n", encoding="utf-8")
    assert any("не указаны источник и право" in p for p in check(root, mode="DEMO"))


def test_design_rules_describe_the_image_passport():
    from office import design
    rules = design.rules_block()
    assert "sha256:" in rules and "ии:да/нет" in rules and "только владелец" in rules


# --- правила интерфейса (DESIGN_PATTERNS.md): то, что видно по коду без браузера ---

def _with_css(tmp_path, css):
    root = site(tmp_path)
    (root / "style.css").write_text(css, encoding="utf-8")
    return check(root)


def test_transition_all_is_caught(tmp_path):
    assert any("transition: all" in p for p in _with_css(tmp_path, "a{transition:all .3s}"))


def test_listed_transition_properties_pass(tmp_path):
    assert _with_css(tmp_path, "a{transition:transform .3s,opacity .3s}") == []


def test_transition_all_inside_a_comment_is_not_counted(tmp_path):
    assert _with_css(tmp_path, "/* transition: all .3s */ a{color:red}") == []


def test_animation_without_reduced_motion_is_caught(tmp_path):
    css = "@keyframes up{from{opacity:.6}to{opacity:1}} p{animation:up 1s}"
    assert any("prefers-reduced-motion" in p for p in _with_css(tmp_path, css))


def test_animation_with_reduced_motion_guard_passes(tmp_path):
    css = ("@media (prefers-reduced-motion:no-preference){"
           "@keyframes up{from{opacity:.6}to{opacity:1}} p{animation:up 1s}}")
    assert _with_css(tmp_path, css) == []


def test_a_page_without_animation_needs_no_reduced_motion(tmp_path):
    assert _with_css(tmp_path, "p{color:#111}") == []


def test_outline_removed_without_replacement_is_caught(tmp_path):
    assert any("outline" in p for p in _with_css(tmp_path, "a:focus{outline:none}"))


def test_outline_removed_with_focus_visible_replacement_passes(tmp_path):
    css = "a{outline:none} a:focus-visible{outline:2px solid #123}"
    assert _with_css(tmp_path, css) == []


def test_image_without_size_is_caught(tmp_path):
    root = site(tmp_path, {"index.html": GOOD.replace(' width="640" height="480"', "")})
    assert any("без width и height" in p for p in check(root))


def test_image_with_aspect_ratio_passes(tmp_path):
    html = GOOD.replace(' width="640" height="480"', ' style="aspect-ratio:4/3"')
    assert check(site(tmp_path, {"index.html": html})) == []


def test_image_with_only_width_is_caught(tmp_path):
    html = GOOD.replace(' width="640" height="480"', ' width="640"')
    assert any("без width и height" in p for p in check(site(tmp_path, {"index.html": html})))


def test_a_heavy_site_is_caught(tmp_path):
    root = site(tmp_path)
    (root / "big.png").write_bytes(b"0" * 1_600_000)
    assert any("бюджет" in p for p in check(root))


def test_a_light_site_passes_the_budget(tmp_path):
    root = site(tmp_path)
    (root / "ok.js").write_bytes(b"0" * 100_000)
    assert not any("бюджет" in p for p in check(root))


# --- v37: признаки комплаенса -----------------------------------------------------------
FORM = ('<form action="https://formspree.io/f/abc" method="post">'
        '<input name="navn" autocomplete="name"><input type="email" name="epost">'
        '<button>Send</button></form>')
FOOT = '<footer><a href="personvern.html">Personvernerklæring</a> Org.nr 912 345 678</footer>'


def _compliance_site(tmp_path, body_extra="", head_extra=""):
    page = GOOD.replace("</body>", body_extra + "</body>").replace(
        "</head>", head_extra + "</head>")
    root = site(tmp_path, {"index.html": page})
    (root / "personvern.html").write_text(GOOD.replace("Парикмахерская «Волна»", "Personvern"),
                                          encoding="utf-8")
    return root


def test_compliance_is_silent_in_demo(tmp_path):
    root = _compliance_site(tmp_path, FORM, '<script src="https://www.googletagmanager.com/gtm.js"></script>')
    assert not any("конфиденц" in p or "согласи" in p for p in check(root, mode="DEMO"))


@pytest.mark.parametrize("mode", ["STAGING", "PRODUCTION"])
def test_form_with_personal_fields_needs_privacy_link(tmp_path, mode):
    root = _compliance_site(tmp_path, FORM)
    assert any("политику конфиденциальности" in p for p in check(root, mode=mode))


def test_privacy_link_clears_the_form_problem(tmp_path):
    root = _compliance_site(tmp_path, FORM + FOOT)
    assert not any("политику конфиденциальности" in p for p in check(root, mode="PRODUCTION"))


def test_form_without_personal_fields_needs_no_privacy_link(tmp_path):
    root = _compliance_site(tmp_path, '<form action="https://x.no/s"><input name="q"></form>')
    assert not any("политику конфиденциальности" in p for p in check(root, mode="STAGING"))


def test_tracker_without_consent_banner_is_caught(tmp_path):
    root = _compliance_site(tmp_path, "",
                            '<script src="https://www.googletagmanager.com/gtm.js"></script>')
    found = check(root, mode="STAGING")
    assert any("googletagmanager.com" in p and "§ 3-15" in p for p in found)


def test_embedded_map_and_video_count_as_trackers(tmp_path):
    root = _compliance_site(tmp_path, '<iframe src="https://www.google.com/maps/embed?pb=1">'
                                      '</iframe>')
    assert any("maps/embed" in p for p in check(root, mode="STAGING"))


def test_banner_sign_clears_tracker_problem(tmp_path):
    root = _compliance_site(
        tmp_path, '<div id="cookie-banner">Vi bruker informasjonskapsler</div>',
        '<script src="https://www.googletagmanager.com/gtm.js"></script>')
    assert not any("согласи" in p for p in check(root, mode="STAGING"))


def test_external_fonts_are_flagged_outside_demo(tmp_path):
    root = _compliance_site(
        tmp_path, '', '<link href="https://fonts.googleapis.com/css2?family=Inter" rel="stylesheet">')
    assert any("fonts.googleapis.com" in p and "@font-face" in p
               for p in check(root, mode="STAGING"))
    assert not any("fonts.googleapis.com" in p for p in check(root, mode="DEMO"))


@pytest.mark.parametrize("host", ["fonts.gstatic.com", "use.typekit.net", "fast.fonts.net",
                                  "use.fontawesome.com", "kit.fontawesome.com"])
def test_every_listed_font_host_is_flagged(tmp_path, host):
    root = _compliance_site(tmp_path, '', f'<link href="https://{host}/x.css" rel="stylesheet">')
    assert any(host in p for p in check(root, mode="STAGING"))


def test_self_hosted_font_is_not_flagged(tmp_path):
    root = _compliance_site(
        tmp_path, '', '<style>@font-face{font-family:X;src:url(fonts/x.woff2)}</style>')
    assert not any("шрифт" in p for p in check(root, mode="STAGING"))


def test_org_number_is_asked_only_in_production(tmp_path):
    root = _compliance_site(tmp_path)
    assert not any("организационного номера" in p for p in check(root, mode="STAGING"))
    assert any("организационного номера" in p for p in check(root, mode="PRODUCTION"))
    root2 = _compliance_site(tmp_path / "b", FOOT)
    assert not any("организационного номера" in p for p in check(root2, mode="PRODUCTION"))


def test_phone_number_is_not_mistaken_for_org_number(tmp_path):
    root = _compliance_site(tmp_path, "<p>Ring oss: 123 456 789</p>")
    assert any("организационного номера" in p for p in check(root, mode="PRODUCTION"))


def test_shop_needs_terms_and_withdrawal_page(tmp_path):
    root = _compliance_site(tmp_path, FOOT)
    (root / "products.json").write_text('{"products": []}', encoding="utf-8")
    assert any("angrerett" in p for p in check(root, mode="STAGING"))
    page = (root / "index.html").read_text(encoding="utf-8")
    (root / "index.html").write_text(page.replace(
        "</body>", '<a href="vilkar.html">Kjøpsvilkår og angrerett</a></body>'), encoding="utf-8")
    (root / "vilkar.html").write_text(GOOD.replace("Парикмахерская «Волна»", "Vilkår"),
                                      encoding="utf-8")
    assert not any("angrerett" in p for p in check(root, mode="STAGING"))


def test_messages_never_claim_legal_compliance(tmp_path):
    root = _compliance_site(tmp_path, FORM,
                            '<script src="https://www.googletagmanager.com/gtm.js"></script>')
    for p in check(root, mode="PRODUCTION"):
        assert "соответствует GDPR" not in p and "законно" not in p


# --- v39: раздел «Запрещено» в DESIGN.md --------------------------------------------------
from office.design import forbidden  # noqa: E402

BAN = DESIGN_OK + "\n## Запрещено\n- нумерация секций «01 / 02 / 03»\n- моноширинные подписи\n" \
    "- кнопки-таблетки\n- курсивные акцентные слова в заголовках\n- кремовый или почти белый фон\n"


def test_forbidden_section_is_parsed():
    assert forbidden(BAN) == ["нумерация секций «01 / 02 / 03»", "моноширинные подписи",
                              "кнопки-таблетки", "курсивные акцентные слова в заголовках",
                              "кремовый или почти белый фон"]


def test_forbidden_section_ends_at_next_heading():
    text = "## Запрещено\n- одно\n\n## Шрифты\n- font-body: Inter\n"
    assert forbidden(text) == ["одно"]


def test_no_forbidden_section_means_nothing():
    assert forbidden(DESIGN_OK) == []


def _ban_problems(tmp_path, css="body{background:#fff;color:#1d1b19}", page=None, design=BAN):
    return [p for p in check(designed(tmp_path, design=design, css=css, page=page))
            if "«Запрещено»" in p]


def test_clean_site_passes_every_ban(tmp_path):
    assert _ban_problems(tmp_path) == []


def test_numbered_sections_are_caught(tmp_path):
    page = GOOD.replace("</body>", "<h2>01 / Меню</h2><span>01</span><span>02</span></body>")
    assert any("нумерация" in p for p in _ban_problems(tmp_path, page=page))


def test_one_number_is_not_numbering(tmp_path):
    page = GOOD.replace("</body>", "<p>Открыто с 01</p><span>07</span></body>")
    assert not any("нумерация" in p for p in _ban_problems(tmp_path, page=page))


def test_monospace_outside_code_is_caught(tmp_path):
    css = "body{background:#fff}.label{font-family:'DejaVu Sans Mono',monospace}"
    assert any("моноширин" in p for p in _ban_problems(tmp_path, css=css))


def test_monospace_in_code_blocks_is_allowed(tmp_path):
    css = "body{background:#fff}code,pre{font-family:monospace}"
    assert not any("моноширин" in p for p in _ban_problems(tmp_path, css=css))


def test_pill_buttons_are_caught(tmp_path):
    css = "body{background:#fff}.btn{border-radius:999px;padding:1rem}"
    assert any("таблетки" in p for p in _ban_problems(tmp_path, css=css))


def test_small_radius_buttons_pass(tmp_path):
    css = "body{background:#fff}.btn{border-radius:12px}"
    assert not any("таблетки" in p for p in _ban_problems(tmp_path, css=css))


def test_italic_word_in_heading_is_caught(tmp_path):
    page = GOOD.replace("<h1>Стрижки в Осло</h1>", "<h1>Стрижки <em>в Осло</em></h1>")
    assert any("курсивные" in p for p in _ban_problems(tmp_path, page=page))


def test_italic_outside_headings_passes(tmp_path):
    page = GOOD.replace("</body>", "<p>Это <em>важно</em></p></body>")
    assert not any("курсивные" in p for p in _ban_problems(tmp_path, page=page))


def test_cream_background_is_caught_directly_and_through_variable(tmp_path):
    assert any("кремовый" in p for p in _ban_problems(tmp_path, css="body{background:#faf6ef}"))
    css = ":root{--bg:#f7f1e3}body{background:var(--bg)}"
    assert any("кремовый" in p for p in _ban_problems(tmp_path / "v", css=css))


def test_white_and_dark_backgrounds_are_not_cream(tmp_path):
    assert not any("кремовый" in p for p in _ban_problems(tmp_path, css="body{background:#ffffff}"))
    assert not any("кремовый" in p for p in
                   _ban_problems(tmp_path / "d", css="body{background:#0e0f12}"))


def test_unknown_ban_is_not_checked_and_not_an_error(tmp_path):
    design = DESIGN_OK + "\n## Запрещено\n- стоковые фото рукопожатий\n"
    assert _ban_problems(tmp_path, design=design) == []


def test_ban_only_triggers_when_listed(tmp_path):
    css = "body{background:#faf6ef}.btn{border-radius:999px}"
    assert _ban_problems(tmp_path, css=css, design=DESIGN_OK + "\n## Запрещено\n- кремовый фон\n") \
        and not any("таблетки" in p for p in
                    _ban_problems(tmp_path / "x", css=css,
                                  design=DESIGN_OK + "\n## Запрещено\n- кремовый фон\n"))
