"""Проверка сайта вместо тестов: без неё кнопка Merge для лендинга не появится никогда."""
import sys
from pathlib import Path

import pytest

from office.webcheck import check, main

GOOD = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Парикмахерская «Волна»</title><link rel="stylesheet" href="style.css"></head>
<body><h1>Стрижки в Осло</h1><a href="prices.html">Цены</a>
<img src="photo.jpg" alt="Зал"></body></html>
"""


def site(tmp_path, pages=None, assets=("style.css", "photo.jpg")):
    pages = pages or {"index.html": GOOD}
    for name, text in pages.items():
        f = tmp_path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    for a in assets:
        (tmp_path / a).write_text("", encoding="utf-8")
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


@pytest.mark.parametrize("url", ["https://example.com/a", "mailto:a@b.no", "tel:+4712345678",
                                 "#", "data:image/png;base64,AAA"])
def test_external_and_special_links_are_not_checked(tmp_path, url):
    """Внешние адреса и спецсхемы не наше дело. Якоря проверяются отдельно."""
    root = site(tmp_path, {"index.html": GOOD.replace("prices.html", url)})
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
