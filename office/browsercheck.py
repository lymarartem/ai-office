"""Проверка сайта в настоящем браузере: как его увидят на телефоне и на компьютере.

webcheck читает HTML как текст и не видит того, что видно только при отрисовке:
страница шире экрана телефона и уезжает вбок, скрипт падает и переключатель языка
молча не работает. Здесь сайт открывается в браузере в двух размерах, и заодно
снимается главная страница — владельцу проще один раз посмотреть, чем читать
отчёт агента о вёрстке, которую агент сам не видел.

Запуск: python browsercheck.py <папка сайта> [папка для снимков]
Код выхода: 0 — замечаний нет, 1 — есть, 3 — проверять нечем (нет Playwright
или браузера). Тройка не провал сайта: бот скажет, что проверка не установлена.
"""
from __future__ import annotations

import sys
from pathlib import Path

try:
    from office.design import contrast_ratio, needed_ratio
    from office.webcheck import html_files
except ImportError:  # запуск скриптом из папки office
    from design import contrast_ratio, needed_ratio
    from webcheck import html_files

PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 800}
SIZES = (("телефон", "phone", PHONE), ("компьютер", "desktop", DESKTOP))
NOT_INSTALLED = 3
MID_WIDTHS = (600, 768, 1024)  # планшеты и узкие окна: между телефоном и компьютером
MAX_TABS = 40                  # сколько раз нажать Tab, обходя страницу
MIN_TEXT_PX = 14         # мельче на телефоне не читают
MIN_TAP_PX = 40          # палец; в правилах агенту — 44, здесь небольшой допуск
SHOW_EXAMPLES = 3        # сколько примеров каждого замечания показывать
SHOT_HEIGHT = 1800       # снимок длиннее не нужен, а Telegram не любит простыни
LOAD_TIMEOUT_MS = 15000
INSTALL_HINT = ("Браузерная проверка не установлена. В папке бота: "
                ".venv\\Scripts\\python -m pip install playwright")

DESIGN_JS = """() => {
  const vis = el => {
    const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden'
      && cs.display !== 'none' && parseFloat(cs.opacity) > 0.05;
  };
  const rgb = s => { const m = s.match(/rgba?\\(([^)]+)\\)/); if (!m) return null;
    const p = m[1].split(',').map(x => parseFloat(x)); return {c: p.slice(0, 3), a: p.length > 3 ? p[3] : 1}; };
  const bgOf = el => { for (let e = el; e; e = e.parentElement) {
      const cs = getComputedStyle(e);
      if (cs.backgroundImage && cs.backgroundImage !== 'none') return null;
      const c = rgb(cs.backgroundColor);
      if (c && c.a > 0.95) return c.c; }
    return [255, 255, 255]; };
  const name = el => el.tagName.toLowerCase() + (el.id ? '#' + el.id : '')
    + (el.classList.length ? '.' + el.classList[0] : '');
  const text = [], taps = [];
  for (const el of document.body.querySelectorAll('*')) {
    if (!vis(el)) continue;
    const own = Array.from(el.childNodes).filter(n => n.nodeType === 3
      && n.textContent.trim().length > 1).map(n => n.textContent.trim()).join(' ');
    if (own) {
      const cs = getComputedStyle(el), fg = rgb(cs.color), bg = bgOf(el);
      text.push({sel: name(el), t: own.slice(0, 30), size: parseFloat(cs.fontSize),
        weight: parseInt(cs.fontWeight) || 400, fg: fg ? fg.c : null, bg: bg});
    }
    const tag = el.tagName;
    const btn = ['BUTTON', 'INPUT', 'SELECT', 'TEXTAREA'].includes(tag)
      || (tag === 'A' && getComputedStyle(el).display !== 'inline' && !el.closest('p,li'));
    if (btn && !(tag === 'INPUT' && ['hidden', 'checkbox', 'radio'].includes(el.type))) {
      const r = el.getBoundingClientRect();
      taps.push({sel: name(el), t: (el.innerText || el.value || el.placeholder || '').trim().slice(0, 24),
        w: Math.round(r.width), h: Math.round(r.height)});
    }
  }
  return {text, taps};
}"""


FOCUS_JS = """() => {
  const sig = el => { const cs = getComputedStyle(el);
    return [cs.outlineStyle, cs.outlineWidth, cs.outlineColor, cs.boxShadow, cs.borderColor,
      cs.backgroundColor, cs.color, cs.textDecorationLine, cs.transform].join('|'); };
  const sel = 'a[href],button,input:not([type=hidden]),select,textarea,[tabindex]:not([tabindex="-1"])';
  const all = Array.from(document.querySelectorAll(sel)).filter(el => {
    const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; });
  all.forEach((el, i) => { el.dataset.fx = i; el.dataset.fxBefore = sig(el); });
  return all.length;
}"""

FOCUS_NOW_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body || el.dataset.fx === undefined) return null;
  const cs = getComputedStyle(el);
  const sig = [cs.outlineStyle, cs.outlineWidth, cs.outlineColor, cs.boxShadow, cs.borderColor,
    cs.backgroundColor, cs.color, cs.textDecorationLine, cs.transform].join('|');
  const name = el.tagName.toLowerCase() + (el.id ? '#' + el.id : '')
    + (el.classList.length ? '.' + el.classList[0] : '');
  return {i: el.dataset.fx, sel: name, t: (el.innerText || el.value || '').trim().slice(0, 24),
    changed: sig !== el.dataset.fxBefore,
    outline: cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) > 0};
}"""

RUNNING_JS = """() => document.getAnimations().filter(a => a.playState === 'running'
  && a.effect && a.effect.getComputedTiming().iterations === Infinity).length"""


def _launch(p):
    """Свой Chromium Playwright, а если его не поставили — Edge, который уже есть
    в Windows. На ноутбуке с ARM это ещё и родной браузер, без эмуляции."""
    try:
        return p.chromium.launch()
    except Exception:  # noqa: BLE001 — пробуем следующий
        return p.chromium.launch(channel="msedge")


def _first_line(text: str, limit: int = 200) -> str:
    return (str(text).strip().splitlines() or [""])[0][:limit]


def check(root: Path, shots: Path | None = None) -> list[str]:
    from playwright.sync_api import Error as PlaywrightError, sync_playwright

    root = root.resolve()
    pages = html_files(root)
    problems: list[str] = []
    with sync_playwright() as p:
        browser = _launch(p)
        try:
            for path in pages:
                problems += _a11y_page(browser, path, path.relative_to(root).as_posix(),
                                       PlaywrightError)
            for label, key, size in SIZES:
                phone = key == "phone"
                ctx = browser.new_context(viewport=size, device_scale_factor=2 if phone else 1,
                                          is_mobile=phone, has_touch=phone)
                for path in pages:
                    rel = path.relative_to(root).as_posix()
                    problems += _check_page(ctx, path, rel, label, size["width"],
                                            PlaywrightError)
                    if shots is not None and rel == "index.html":
                        _shoot(ctx, path, shots / f"{key}.png", size["width"])
                ctx.close()
        finally:
            browser.close()
    return problems


def focus_problems(seen: list[dict], total: int, rel: str) -> list[str]:
    """Что видно с клавиатуры. seen — по одному словарю на каждый элемент, на который
    встал фокус при Tab. Чистая функция: тестируется без браузера."""
    out: list[str] = []
    hidden = [t for t in seen if not (t["changed"] or t["outline"])]
    if hidden:
        ex = "; ".join(f"{t['sel']} «{t['t']}»" for t in hidden[:SHOW_EXAMPLES])
        out.append(f"{rel}: клавиатура: у {len(hidden)} из {len(seen)} элементов не видно, где "
                   f"фокус: {ex} — человек с клавиатуры теряется на странице")
    if total and not seen:
        out.append(f"{rel}: клавиатура: Tab не доходит ни до одной из {total} ссылок и "
                   "кнопок страницы")
    return out


def motion_problems(running: int, rel: str) -> list[str]:
    if running:
        return [f"{rel}: при включённом «уменьшить движение» в системе продолжают крутиться "
                f"{running} бесконечных анимаций — отключи их в "
                "@media (prefers-reduced-motion: reduce)"]
    return []


def _a11y_page(browser, path: Path, rel: str, PlaywrightError) -> list[str]:
    """Промежуточные ширины, клавиатура и «уменьшить движение» — в настоящем браузере."""
    out: list[str] = []
    try:
        for width in MID_WIDTHS:
            ctx = browser.new_context(viewport={"width": width, "height": 800})
            page = ctx.new_page()
            page.goto(path.as_uri(), wait_until="load", timeout=LOAD_TIMEOUT_MS)
            page.wait_for_timeout(200)
            wide = page.evaluate("() => document.documentElement.scrollWidth")
            if wide > width + 1:
                out.append(f"{rel} (ширина {width} px): страница шире окна — {wide} px: "
                           "на планшете или в узком окне появится прокрутка вбок")
            ctx.close()
        ctx = browser.new_context(viewport=DESKTOP)
        page = ctx.new_page()
        page.goto(path.as_uri(), wait_until="load", timeout=LOAD_TIMEOUT_MS)
        page.wait_for_timeout(200)
        total = page.evaluate(FOCUS_JS)
        seen: dict[str, dict] = {}
        for _ in range(min(MAX_TABS, total + 1)):
            page.keyboard.press("Tab")
            now = page.evaluate(FOCUS_NOW_JS)
            if now and now["i"] not in seen:
                seen[now["i"]] = now
        out += focus_problems(list(seen.values()), total, rel)
        ctx.close()
        ctx = browser.new_context(viewport=DESKTOP, reduced_motion="reduce")
        page = ctx.new_page()
        page.goto(path.as_uri(), wait_until="load", timeout=LOAD_TIMEOUT_MS)
        page.wait_for_timeout(400)
        out += motion_problems(page.evaluate(RUNNING_JS), rel)
        ctx.close()
    except PlaywrightError as e:
        out.append(f"{rel}: проверка клавиатуры и движения не состоялась — {_first_line(e)}")
    return out


def _check_page(ctx, path: Path, rel: str, label: str, screen: int,
                PlaywrightError) -> list[str]:
    page = ctx.new_page()
    errors: list[str] = []
    missing: list[str] = []
    page.on("pageerror", lambda e: errors.append(_first_line(e)))
    # Неудачную загрузку чужого ресурса (шрифт, картинка с сервиса) браузер тоже
    # пишет в консоль как ошибку — это не поломка сайта, особенно без сети. Своё
    # отсутствующее ловим отдельно, по file://.
    page.on("console", lambda m: m.type == "error"
            and not m.text.startswith("Failed to load resource")
            and errors.append(_first_line(m.text)))
    page.on("requestfailed", lambda r: r.url.startswith("file://")
            and missing.append(r.url.rsplit("/", 1)[-1]))
    found: list[str] = []
    try:
        page.goto(path.as_uri(), wait_until="load", timeout=LOAD_TIMEOUT_MS)
        page.wait_for_timeout(300)  # дать скриптам отработать после load
        # Сравниваем с шириной экрана, а не с innerWidth: мобильный браузер под
        # слишком широкую страницу растягивает и окно, уменьшая всё целиком, —
        # innerWidth тогда равен ширине страницы, и сравнение ничего не видит.
        width = page.evaluate("() => document.documentElement.scrollWidth")
        if width > screen + 1:
            found.append(f"{rel} ({label}): страница шире экрана — {width} px при ширине "
                         f"{screen} px: на телефоне всё уменьшится или уедет вбок")
    except PlaywrightError as e:
        found.append(f"{rel} ({label}): страница не открылась — {_first_line(e)}")
    for err in dict.fromkeys(errors):
        found.append(f"{rel} ({label}): ошибка в скрипте — {err}")
    for name in dict.fromkeys(missing):
        found.append(f"{rel} ({label}): не загрузился свой файл {name}")
    if not found:
        found += _design_findings(page, rel, label, screen)
    page.close()
    return found


def design_problems(data: dict, rel: str, label: str, phone: bool) -> list[str]:
    """Дизайнерские замечания по данным из DESIGN_JS. Чистая функция: тестируется
    без браузера. Размеры и касания — на телефоне, контраст — на компьютере, чтобы
    одно и то же не повторялось дважды."""
    out: list[str] = []
    if phone:
        small = [t for t in data.get("text", []) if t["size"] < MIN_TEXT_PX]
        if small:
            ex = "; ".join(f"{t['sel']} «{t['t']}» {t['size']:g} px"
                           for t in small[:SHOW_EXAMPLES])
            out.append(f"{rel} ({label}): дизайн: мелкий текст (меньше {MIN_TEXT_PX} px), "
                       f"{len(small)} мест: {ex}")
        tight = [t for t in data.get("taps", []) if t["w"] < MIN_TAP_PX or t["h"] < MIN_TAP_PX]
        if tight:
            ex = "; ".join(f"{t['sel']} «{t['t']}» {t['w']}×{t['h']}"
                           for t in tight[:SHOW_EXAMPLES])
            out.append(f"{rel} ({label}): дизайн: кнопки меньше {MIN_TAP_PX} px "
                       f"для пальца, {len(tight)} шт.: {ex}")
    else:
        weak = []
        for t in data.get("text", []):
            if not t.get("fg") or not t.get("bg"):
                continue  # фон-картинка или градиент: контраст не посчитать
            ratio = contrast_ratio(tuple(t["fg"]), tuple(t["bg"]))
            if ratio < needed_ratio(t["size"], t["weight"]):
                weak.append((ratio, t))
        if weak:
            weak.sort(key=lambda x: x[0])
            ex = "; ".join(f"{t['sel']} «{t['t']}» {r:.1f}:1" for r, t in weak[:SHOW_EXAMPLES])
            out.append(f"{rel} ({label}): дизайн: слабый контраст текста, {len(weak)} мест: "
                       f"{ex} (нужно не меньше 4.5:1, у крупного 3:1)")
    return out


def _design_findings(page, rel: str, label: str, screen: int) -> list[str]:
    try:
        data = page.evaluate(DESIGN_JS)
    except Exception:  # noqa: BLE001 — не посчитали: не повод ронять проверку
        return []
    return design_problems(data, rel, label, phone=screen <= PHONE["width"])


def _shoot(ctx, path: Path, out: Path, width: int) -> None:
    page = ctx.new_page()
    try:
        page.goto(path.as_uri(), wait_until="load", timeout=LOAD_TIMEOUT_MS)
        height = page.evaluate("() => document.documentElement.scrollHeight")
        out.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(out), full_page=True,
                        clip={"x": 0, "y": 0, "width": width,
                              "height": max(1, min(height, SHOT_HEIGHT))})
    except Exception:  # noqa: BLE001 — снимок не повод валить проверку
        pass
    finally:
        page.close()


def main(argv: list[str]) -> int:
    if not argv:
        print("Использование: browsercheck.py <папка сайта> [папка для снимков]")
        return 2
    root = Path(argv[0])
    shots = Path(argv[1]) if len(argv) > 1 else None
    try:
        import playwright  # noqa: F401
    except ImportError:
        print(INSTALL_HINT)
        return NOT_INSTALLED
    try:
        problems = check(root, shots)
    except Exception as e:  # noqa: BLE001 — нет браузера, сломан Playwright
        print(f"Браузерная проверка не запустилась: {_first_line(e)}\n{INSTALL_HINT}")
        return NOT_INSTALLED
    pages = len(html_files(root))
    if problems:
        print(f"Проверка в браузере: {len(problems)} замечаний")
        print("\n".join(f"- {p}" for p in problems))
        return 1
    print(f"Проверка в браузере: страниц {pages}, телефон и компьютер — без замечаний")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
