"""Проверка сайта в настоящем браузере. Нужен Playwright с браузером — иначе пропуск."""
import sys
from pathlib import Path

import pytest

from office import browsercheck

pytest.importorskip("playwright")


def _browser_works():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browsercheck._launch(p).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _browser_works(), reason="нет браузера для Playwright")

HEAD = ("<!doctype html><html lang='no'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>T</title></head><body>")


def _site(tmp_path, body, extra=None):
    (tmp_path / "index.html").write_text(HEAD + body + "</body></html>", encoding="utf-8")
    for name, text in (extra or {}).items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    return tmp_path


def test_a_clean_page_passes_and_is_photographed(tmp_path):
    site = tmp_path / "s"
    site.mkdir()
    _site(site, "<h1>Kaffe Nord</h1><p>Espresso 39 kr</p>")
    shots = tmp_path / "shots"
    assert browsercheck.check(site, shots) == []
    assert (shots / "phone.png").stat().st_size > 1000, "снимка с телефона нет"
    assert (shots / "desktop.png").exists()


def test_a_page_wider_than_the_phone_is_caught(tmp_path):
    """Вёрстку агент не видит: широкая таблица уезжает вбок, а он пишет «адаптивно»."""
    problems = browsercheck.check(_site(tmp_path, "<div style='width:900px'>меню</div>"))
    assert any("шире экрана" in p and "телефон" in p for p in problems), problems
    assert not any("компьютер" in p for p in problems), "на компьютере 900 px помещаются"


def test_a_crashing_script_is_caught(tmp_path):
    """Упавший скрипт = молча неработающий переключатель языка."""
    problems = browsercheck.check(_site(tmp_path, "<h1>K</h1><script>nope();</script>"))
    assert any("ошибка в скрипте" in p for p in problems), problems


def test_a_missing_own_file_is_caught(tmp_path):
    problems = browsercheck.check(_site(tmp_path, "<h1>K</h1><script src='lang.js'></script>"))
    assert any("lang.js" in p for p in problems), problems


def test_a_foreign_resource_that_fails_offline_is_not_the_sites_fault(tmp_path):
    """QR-код с внешнего сервиса без сети не грузится — это не поломка сайта."""
    body = "<h1>K</h1><img alt='qr' src='https://127.0.0.1:9/x.png'>"
    assert browsercheck.check(_site(tmp_path, body)) == []


def test_main_says_how_to_install_when_playwright_is_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "playwright", None)
    assert browsercheck.main([str(_site(tmp_path, "<h1>K</h1>"))]) == browsercheck.NOT_INSTALLED
    assert "pip install playwright" in capsys.readouterr().out


def test_main_exit_codes(tmp_path):
    ok = tmp_path / "ok"; ok.mkdir()
    bad = tmp_path / "bad"; bad.mkdir()
    _site(ok, "<h1>K</h1>")
    _site(bad, "<h1>K</h1><script>nope();</script>")
    assert browsercheck.main([str(ok)]) == 0
    assert browsercheck.main([str(bad)]) == 1



# ── дизайн в настоящем браузере (v24) ──────────────────────────────────────

def test_a_real_page_with_pale_tiny_text_is_flagged(tmp_path):
    from office.browsercheck import check
    (tmp_path / "index.html").write_text(
        "<!doctype html><html lang='no'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'><title>T</title>"
        "</head><body style='background:#fff'><h1>Hei</h1>"
        "<p style='color:#bbb;font-size:16px'>Bleik tekst</p>"
        "<p style='font-size:11px'>Liten tekst</p>"
        "<a href='index.html' style='display:inline-block;width:20px;height:20px'>x</a>"
        "</body></html>", encoding="utf-8")
    out = "\n".join(check(tmp_path))
    assert "слабый контраст" in out and "мелкий текст" in out and "кнопки меньше" in out, out


def test_a_well_made_page_has_no_design_findings(tmp_path):
    from office.browsercheck import check
    (tmp_path / "index.html").write_text(
        "<!doctype html><html lang='no'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'><title>T</title>"
        "<style>body{font:16px/1.6 sans-serif;color:#1d1b19;background:#faf7f2;margin:0}"
        "a.btn{display:inline-block;min-width:44px;min-height:44px;padding:12px 20px;"
        "background:#c2410c;color:#fff;text-decoration:none}</style></head>"
        "<body><h1>Hei</h1><p>God tekst som kan leses.</p>"
        "<a class='btn' href='index.html'>Bestill bord</a></body></html>", encoding="utf-8")
    assert check(tmp_path) == []


# ── доступность в настоящем браузере (v33) ─────────────────────────────────

PAGE = ("<!doctype html><html lang='no'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'><title>T</title>"
        "<style>{css}</style></head><body><h1>Hei</h1>{body}</body></html>")


def _page(tmp_path, css="body{font:16px sans-serif;color:#1d1b19;background:#faf7f2}", body=""):
    (tmp_path / "index.html").write_text(PAGE.format(css=css, body=body), encoding="utf-8")
    return tmp_path


def test_a_hidden_focus_is_caught(tmp_path):
    root = _page(tmp_path, css="body{font:16px sans-serif;color:#1d1b19;background:#faf7f2}"
                 "a{display:inline-block;min-height:44px;min-width:44px;outline:none}",
                 body="<a href='index.html'>En</a> <a href='index.html'>To</a>")
    out = "\n".join(browsercheck.check(root))
    assert "клавиатура" in out and "2 из 2" in out, out


def test_a_visible_focus_passes(tmp_path):
    root = _page(tmp_path, css="body{font:16px sans-serif;color:#1d1b19;background:#faf7f2}"
                 "a{display:inline-block;min-height:44px;min-width:44px}"
                 "a:focus-visible{outline:3px solid #c2410c}",
                 body="<a href='index.html'>En</a>")
    assert browsercheck.check(root) == []


def test_default_browser_focus_ring_counts(tmp_path):
    root = _page(tmp_path, body="<a href='index.html' style='display:inline-block;min-height:44px;"
                 "min-width:44px'>En</a>")
    assert browsercheck.check(root) == []


def test_infinite_animation_must_stop_for_reduced_motion(tmp_path):
    css = ("body{font:16px sans-serif;color:#1d1b19;background:#faf7f2}"
           "@keyframes s{to{transform:rotate(360deg)}}.x{width:20px;height:20px;"
           "animation:s 2s linear infinite}")
    out = "\n".join(browsercheck.check(_page(tmp_path, css=css, body="<div class='x'></div>")))
    assert "уменьшить движение" in out, out


def test_animation_switched_off_for_reduced_motion_passes(tmp_path):
    css = ("body{font:16px sans-serif;color:#1d1b19;background:#faf7f2}"
           "@keyframes s{to{transform:rotate(360deg)}}.x{width:20px;height:20px;"
           "animation:s 2s linear infinite}"
           "@media (prefers-reduced-motion:reduce){.x{animation:none}}")
    assert browsercheck.check(_page(tmp_path, css=css, body="<div class='x'></div>")) == []


def test_a_page_that_overflows_only_at_tablet_width_is_caught(tmp_path):
    css = ("body{font:16px sans-serif;color:#1d1b19;background:#faf7f2;margin:0}"
           ".w{width:700px;height:20px;background:#c2410c}"
           "@media (max-width:560px){.w{width:100%}}"
           "@media (min-width:900px){.w{width:100%}}")
    out = "\n".join(browsercheck.check(_page(tmp_path, css=css, body="<div class='w'></div>")))
    assert "(ширина 600 px)" in out, out
    assert "(ширина 768 px)" not in out and "(ширина 1024 px)" not in out, out


def test_focus_problems_is_pure():
    seen = [{"sel": "a.x", "t": "En", "changed": False, "outline": False},
            {"sel": "a.y", "t": "To", "changed": True, "outline": False}]
    assert "1 из 2" in browsercheck.focus_problems(seen, 2, "index.html")[0]
    assert browsercheck.focus_problems([], 0, "index.html") == []
    assert "не доходит" in browsercheck.focus_problems([], 3, "index.html")[0]


def test_motion_problems_is_pure():
    assert browsercheck.motion_problems(0, "index.html") == []
    assert "2 бесконечных" in browsercheck.motion_problems(2, "index.html")[0]
