"""Проверка статического сайта вместо тестов.

У репозитория с лендингом нет папки tests/, поэтому воркер не мог сказать «зелено»,
и кнопка Merge не появлялась никогда. Этот модуль — «тесты» для сайта: он ловит
ровно то, что агент оставляет чаще всего — битые ссылки, пустой заголовок,
забытый lorem ipsum и отсутствие адаптива.

Запускается отдельным процессом, без импорта office:
    python office/webcheck.py <папка>
Код возврата 0 — порядок, 1 — есть нарушения.
"""
import json
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse

try:  # как часть пакета (тесты, бот)
    from office.design import CONCEPT_FIELDS, DESIGN_FILE, LOCK_FILE, concept, design_hash, forbidden, hex_colors, \
        palette, read_lock
    from office.testcount import plural
except ImportError:  # как отдельный скрипт: его папка сама лежит в sys.path
    from design import CONCEPT_FIELDS, DESIGN_FILE, LOCK_FILE, concept, design_hash, forbidden, hex_colors, \
        palette, read_lock
    from testcount import plural

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__"}
# Материал для агента (эталон, образцы), а не страницы сайта: их не проверяем и не
# показываем в браузерной проверке. Остальные папки — часть сайта и проверяются.
EXAMPLE_DIRS = {"reference"}
PLACEHOLDERS = ("lorem ipsum", "placeholder text", "вставьте текст", "ваш текст здесь",
                "todo:", "fixme", "coming soon…")

# Заглушка в квадратных скобках заглавными буквами — [ЦЕНА], [ТЕЛЕФОН], [ЧАСЫ].
# Так агенту велено отмечать факты, которых не было в задаче, вместо того чтобы
# их выдумывать. Страница с такой заглушкой не сломана, но и не готова к показу:
# это и есть список того, что надо спросить у заказчика. Цифры в скобках, вроде
# сносок [1], сюда не попадают — нужна хотя бы одна заглавная буква и три знака.
SLOT = re.compile(r"\[[A-ZА-ЯЁ][A-ZА-ЯЁ0-9 _-]{2,}\]")
INVISIBLE = re.compile(r"<script\b.*?</script>|<style\b.*?</style>|<!--.*?-->",
                       re.S | re.I)

# Контакты из примеров. Это худшее, что может остаться на сайте заказчика: всё
# выглядит готовым, а телефон чужой. Код такую строку не отличит от настоящей,
# поэтому список ведём руками и по известным образцам из документации и шаблонов.
FAKE_CONTACTS = (
    # Любой адрес @example.* и норвежские и соседские example-домены: вживую на
    # сайте стояло post@example.no, а список знал только .com, .org и .net.
    "@example.", "example.no", "example.se", "example.dk",
    "example.com", "example.org", "example.net", "yourdomain", "your-domain",
    "your@email", "youremail@", "email@example", "test@test", "name@example",
    "+1234567890", "+1 234 567", "123-456-7890", "555-0100", "555-01",
    "+7 (999) 999", "+47 000 00 000", "000 00 000",
)
LOCAL_ATTRS = {"href", "src", "poster", "data-src"}


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self.has_viewport = False
        self.lang = ""
        self.links: list[tuple[str, str]] = []   # (атрибут, значение)
        self.ids: list[str] = []
        self.images_without_alt = 0
        self.description = ""
        self.h1 = 0
        self.dead_links = 0          # href="#" и href="": кнопка есть, толку нет
        self.forms_without_action = 0
        self.forms_demo = 0  # <form data-demo>: владелец знает, что заявка никуда не уходит
        self.forms_nowhere: list[str] = []  # action, который статический сайт не примет
        self.forms_https: list[tuple[str, str]] = []  # (action, method) на https

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self._in_title = True
        if tag == "html" and a.get("lang"):
            self.lang = a["lang"]
        if tag == "meta" and a.get("name", "").lower() == "viewport":
            self.has_viewport = True
        if tag == "meta" and a.get("name", "").lower() == "description":
            self.description = (a.get("content") or "").strip()
        if tag == "h1":
            self.h1 += 1
        if tag == "a" and (a.get("href") or "").strip() in ("", "#"):
            self.dead_links += 1
        if tag == "form":
            action = (a.get("action") or "").strip()
            if "data-demo" in a and not action:
                self.forms_demo += 1
            elif not action:
                self.forms_without_action += 1
            elif not action.lower().startswith("https://"):
                self.forms_nowhere.append(action)
            else:
                method = (a.get("method") or "get").strip().lower()
                self.forms_https.append((action, method))
        if tag == "img" and not (a.get("alt") or "").strip():
            self.images_without_alt += 1
        if a.get("id"):
            self.ids.append(a["id"])
        for key in LOCAL_ATTRS & a.keys():
            if a[key]:
                self.links.append((key, a[key]))

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def is_local(url: str) -> bool:
    if url.startswith(("#", "mailto:", "tel:", "data:", "javascript:")):
        return False
    parsed = urlparse(url)
    return not parsed.scheme and not parsed.netloc


def html_files(root: Path) -> list[Path]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS | EXAMPLE_DIRS]
        found += [Path(dirpath) / f for f in filenames if f.lower().endswith((".html", ".htm"))]
    return sorted(found)


def check_page(path: Path, root: Path, form_url: str | None = None,
               mode: str = "DEMO") -> list[str]:
    """form_url: None — адрес форм не проверяем (запуск руками); "" — у проекта
    адреса нет, и любая форма лишняя; строка — форма обязана слать ровно туда."""
    problems = []
    rel = path.relative_to(root).as_posix()
    text = path.read_text(encoding="utf-8", errors="replace")
    page = Page()
    page.feed(text)

    if not page.title.strip():
        problems.append(f"{rel}: пустой <title> — так страница выглядит в поиске и во вкладке")
    if not page.has_viewport:
        problems.append(f"{rel}: нет <meta name=\"viewport\"> — на телефоне сайт развалится")
    if not page.lang:
        problems.append(f"{rel}: у <html> нет атрибута lang")

    low = text.lower()
    for marker in PLACEHOLDERS:
        if marker in low:
            problems.append(f"{rel}: остался текст-заглушка «{marker}»")

    if not page.description:
        problems.append(f"{rel}: нет <meta name=\"description\"> — в поиске под ссылкой "
                        "покажут случайный кусок страницы")
    if page.h1 == 0:
        problems.append(f"{rel}: нет <h1> — ни поиск, ни читалка не поймут, о чём страница")
    elif page.h1 > 1:
        problems.append(f"{rel}: {page.h1} заголовков <h1> — главный на странице один")
    if page.dead_links:
        word = "ссылка" if page.dead_links == 1 else "ссылок"
        problems.append(f"{rel}: {page.dead_links} {word} вида href=\"#\" — "
                        "посетитель нажмёт, и ничего не произойдёт")
    said = low.replace("data-demo", "")  # сам атрибут не считается словом «demo» на странице
    if page.forms_demo and mode != "DEMO":
        # Режим задаёт владелец (/mode), а не страница: пометка data-demo — слова агента,
        # и снять ею блокировку нельзя. Вне демо форма обязана работать.
        problems.append(f"{rel}: форма помечена data-demo, а проект в режиме {mode} — "
                        "в этом режиме форма должна отправлять заявки по-настоящему "
                        "(владелец задаёт адрес командой /form, режим — /mode)")
    elif page.forms_demo and "demo" not in said and "демо" not in said:
        problems.append(f"{rel}: форма помечена data-demo, но на странице нигде не сказано, "
                        "что это демо — посетитель не поймёт, почему заявка не уходит")
    if page.forms_without_action:
        problems.append(f"{rel}: форма без action — отправленное ею уйдёт в никуда")
    # Статический сайт заявку сам не примет: action на свой файл, mailto или http
    # выглядит рабочим, а клиент теряет заявки молча. Нужен https-адрес сервиса форм.
    for action in page.forms_nowhere:
        problems.append(f"{rel}: форма отправляет на «{action}» — статический сайт "
                        "заявку не примет, она потеряется. Нужен https-адрес приёма "
                        "заявок (/form)")
    # https ещё не значит «дойдёт» (замечание Вовы): заявка должна уйти на тот
    # самый адрес, который владелец задал через /form, и методом POST — GET
    # кладёт имя и телефон клиента в адресную строку, историю и логи.
    for action, method in page.forms_https if form_url is not None else ():
        if not form_url:
            problems.append(f"{rel}: форма отправляет на «{action}», а адреса для "
                            "заявок у проекта нет — его задаёт владелец (/form)")
        elif action.rstrip("/") != form_url.rstrip("/"):
            problems.append(f"{rel}: форма отправляет на «{action}», а заявки проекта "
                            f"принимает только «{form_url}» (/form)")
        if method != "post":
            problems.append(f"{rel}: форма отправляет методом {method.upper()} — данные "
                            "клиента уйдут в адресную строку и логи; нужен method=\"POST\"")
    for fake in FAKE_CONTACTS:
        if fake in low:
            problems.append(f"{rel}: контакт из примера «{fake}» — на живом сайте "
                            "это чужой телефон или почта")
            break
    slots = sorted(set(SLOT.findall(INVISIBLE.sub(" ", text))))
    if slots:
        n = len(slots)
        problems.append(f"{rel}: не заполнено {n} {plural(n, 'место', 'места', 'мест')}: "
                        f"{', '.join(slots)} — это данные от заказчика, без них "
                        "страница не готова к показу")
    if page.images_without_alt:
        word = "картинка" if page.images_without_alt == 1 else "картинок"
        problems.append(f"{rel}: {page.images_without_alt} {word} без alt — "
                        "их не прочитает ни поиск, ни читалка для незрячих")

    # 2. битый якорь: ссылка на #раздел, которого на странице нет
    anchors = {i for i in page.ids}
    for attr, url in page.links:
        if attr == "href" and url.startswith("#") and len(url) > 1:
            if unquote(url[1:]) not in anchors:
                problems.append(f"{rel}: ссылка {url} ведёт на несуществующий раздел")

    duplicates = {i for i in page.ids if page.ids.count(i) > 1}
    for dup in sorted(duplicates):
        problems.append(f"{rel}: id=\"{dup}\" встречается несколько раз")

    for attr, url in page.links:
        if not is_local(url):
            continue
        target = (path.parent / unquote(urlparse(url).path)).resolve()
        if urlparse(url).path in ("", "."):
            continue
        if not target.exists():
            problems.append(f"{rel}: {attr}=\"{url}\" ведёт в никуда")
    return problems



STYLE_BLOCK = re.compile(r"<style\b[^>]*>(.*?)</style>", re.S | re.I)
STYLE_ATTR = re.compile(r"""style\s*=\s*("[^"]*"|'[^']*')""", re.I)
MIN_PALETTE = 2


def _css_sources(root: Path) -> list[tuple[str, str]]:
    """(имя, текст) всего, где у сайта задаются цвета: .css, <style>, style=\"\"."""
    out = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS | EXAMPLE_DIRS]
        for name in files:
            f = Path(dirpath) / name
            rel = f.relative_to(root).as_posix()
            low = name.lower()
            if low.endswith(".css"):
                out.append((rel, f.read_text(encoding="utf-8", errors="ignore")))
            elif low.endswith((".html", ".htm")):
                text = f.read_text(encoding="utf-8", errors="ignore")
                inline = "\n".join(STYLE_BLOCK.findall(text) + STYLE_ATTR.findall(text))
                if inline:
                    out.append((rel, inline))
    return out


def check_design(root: Path) -> list[str]:
    """DESIGN.md — договор о внешнем виде. Сайт с брифом без него не готов, а цвета
    вне палитры значат, что страницы клиента начали выглядеть по-разному."""
    design = root / DESIGN_FILE
    if not design.is_file():
        if (root / "BRIEF.md").is_file():
            return [f"нет {DESIGN_FILE}: палитра и шрифты клиента нигде не записаны"]
        return []
    text = design.read_text(encoding="utf-8", errors="ignore")
    lock = root / LOCK_FILE
    if lock.is_file():
        want = read_lock(lock.read_text(encoding="utf-8", errors="ignore"))
        if want != design_hash(text):
            return [f"{DESIGN_FILE} изменён после утверждения владельцем ({LOCK_FILE}): "
                    f"верни утверждённую версию или согласуй новую"]
    declared = palette(text) - {"#ffffff", "#000000"}
    if len(declared) < MIN_PALETTE:
        return [f"{DESIGN_FILE}: записано цветов {len(declared)}, нужно хотя бы "
                f"{MIN_PALETTE} в формате #rrggbb"]
    allowed = palette(text)
    problems = []
    missing = [f for f in CONCEPT_FIELDS if f not in concept(text)]
    if missing:
        problems.append(f"{DESIGN_FILE}: нет концепции, не заполнено: " + ", ".join(missing))
    for rel, css in _css_sources(root):
        extra = list(dict.fromkeys(c for c in hex_colors(css) if c not in allowed))
        if extra:
            shown = ", ".join(extra[:5]) + (" и др." if len(extra) > 5 else "")
            problems.append(f"{rel}: цвета вне палитры {DESIGN_FILE}: {shown}")
    return problems



# --- Запреты владельца из DESIGN.md --------------------------------------------------------
# Запрет «не шаблонно» ничего не проверяет, а конкретный запрет проверяется. Бот знает
# несколько типичных запретов и ищет их по коду; пункты, которых он не знает, доходят
# до агента в промпте, но не проверяются: об этом сообщение говорит прямо.
NUM_NODE = re.compile(r"^0[1-9](?:\s*[/.—–-]\s*\d{1,2})?\.?$")
MONO_FONT = re.compile(r"monospace|\bmono\b|courier|consolas|menlo|\bmonaco\b", re.I)
CODE_SEL = re.compile(r"^\s*(?:code|pre|kbd|samp)(?:\s*,\s*(?:code|pre|kbd|samp))*\s*$", re.I)
BUTTON_SEL = re.compile(r"button|\.btn|\.button|\.cta|\[type=[\"']?submit", re.I)
CSS_RULE = re.compile(r"([^{}@]+)\{([^{}]*)\}")
ITALIC_HEAD = re.compile(r"<h[1-3]\b[^>]*>(?:(?!</h[1-3]>).)*?<(?:em|i)\b", re.I | re.S)


class _TextNodes(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.nodes: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.nodes.append(data.strip())


def _numbering(root, pages, css):
    hits = set()
    for page in pages:
        tn = _TextNodes()
        tn.feed(page.read_text(encoding="utf-8", errors="replace"))
        hits |= {n[:2] for n in tn.nodes if NUM_NODE.match(n)}
    return len(hits) >= 2


def _mono(root, pages, css):
    for sel, body in CSS_RULE.findall(css):
        if re.search(r"font(?:-family)?\s*:[^;]*", body, re.I):
            decl = " ".join(re.findall(r"font(?:-family)?\s*:([^;]*)", body, re.I))
            if MONO_FONT.search(decl) and not CODE_SEL.match(sel):
                return True
    return False


def _pill(root, pages, css):
    for sel, body in CSS_RULE.findall(css):
        if BUTTON_SEL.search(sel):
            for m in re.finditer(r"border-radius\s*:\s*(\d+(?:\.\d+)?)\s*px", body):
                if float(m.group(1)) >= 40:
                    return True
            if re.search(r"border-radius\s*:\s*(?:\d+%|9+\s*\w+|50vh)", body):
                return True
    return False


def _italic_accent(root, pages, css):
    return any(ITALIC_HEAD.search(p.read_text(encoding="utf-8", errors="replace"))
               for p in pages)


def _cream(root, pages, css):
    variables = dict(re.findall(r"(--[\w-]+)\s*:\s*(#[0-9a-fA-F]{3,6})\b", css))
    for sel, body in CSS_RULE.findall(css):
        if not re.search(r"(?:^|,)\s*(?:html|body|:root)\s*(?:,|$)", sel.strip(), re.I):
            continue
        for m in re.finditer(r"background(?:-color)?\s*:\s*(?:(#[0-9a-fA-F]{3,6})|var\((--[\w-]+)\))",
                             body, re.I):
            color = m.group(1) or variables.get(m.group(2))
            if color and _is_cream(color):
                return True
    return False


def _is_cream(color: str) -> bool:
    h = color.lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    if len(h) != 6:
        return False
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return min(r, g, b) >= 0xDC and r - b >= 6


FORBIDDEN_CHECKS = (
    (re.compile(r"нумерац|\b01\s*/\s*02", re.I), _numbering, "нумерация секций «01 / 02»"),
    (re.compile(r"моноширин|monospace|\bmono\b", re.I), _mono, "моноширинный шрифт вне кода"),
    (re.compile(r"таблетк|\bpill|капсул", re.I), _pill, "кнопки-таблетки"),
    (re.compile(r"курсив", re.I), _italic_accent, "курсивные слова в заголовках"),
    (re.compile(r"кремов|почти\s+бел", re.I), _cream, "кремовый фон страницы"),
)


def check_forbidden(root: Path) -> list[str]:
    """Запреты из раздела «## Запрещено» в DESIGN.md. Известные проверяются по коду,
    неизвестные пункты честно называются непроверенными."""
    design = root / DESIGN_FILE
    if not design.is_file():
        return []
    items = forbidden(design.read_text(encoding="utf-8", errors="ignore"))
    if not items:
        return []
    pages = html_files(root)
    css = "\n".join(COMMENT.sub("", c) for _, c in _css_sources(root))
    problems = []
    for item in items:
        for pattern, detect, name in FORBIDDEN_CHECKS:
            if pattern.search(item):
                if detect(root, pages, css):
                    problems.append(f"{DESIGN_FILE}, «Запрещено»: на сайте найдено — {name}")
                break
        # пункт, которого система не знает, не проверяется: он остаётся на агенте и владельце
    return problems


JUNK_SUFFIXES = (".tmp", ".bak", ".orig", ".rej", ".swp", ".log", "~")


def check_junk(root: Path) -> list[str]:
    """Служебные файлы агента (top.tmp, style.css.bak): в сайте клиента им не место."""
    found = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if name.lower().endswith(JUNK_SUFFIXES):
                found.append((Path(dirpath) / name).relative_to(root).as_posix())
    if not found:
        return []
    shown = ", ".join(found[:5]) + (" и др." if len(found) > 5 else "")
    return [f"лишние служебные файлы: {shown} — удали их (git rm)"]


BUDGET_BYTES = 1_500_000          # вся страница с ресурсами (правило: меньше 1.5 МБ)
COMMENT = re.compile(r"/\*.*?\*/", re.S)
IMG_TAG = re.compile(r"<img\b[^>]*>", re.I | re.S)
WEIGHT_SUFFIXES = (".html", ".htm", ".css", ".js", ".mjs", ".svg", ".woff", ".woff2", ".ttf",
                   ".otf", ".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif", ".mp4", ".webm")


def _img_without_size(text: str) -> int:
    """Сколько <img> без width и height: без них страница прыгает, пока грузится картинка."""
    bad = 0
    for tag in IMG_TAG.findall(text):
        low = tag.lower()
        sized = re.search(r"\bwidth\s*=", low) and re.search(r"\bheight\s*=", low)
        if not sized and "aspect-ratio" not in low:
            bad += 1
    return bad


def check_quality(root: Path) -> list[str]:
    """Правила интерфейса, которые видны по коду без браузера (DESIGN_PATTERNS.md):
    лишняя анимация, потерянный фокус, прыгающая вёрстка, вес страницы."""
    problems: list[str] = []
    sources = [(rel, COMMENT.sub("", css)) for rel, css in _css_sources(root)]
    whole = "\n".join(css for _, css in sources).lower()
    for rel, css in sources:
        if re.search(r"transition\s*:\s*all\b", css, re.I):
            problems.append(f"{rel}: transition: all — перечисли свойства (transform, "
                            "opacity), иначе анимируется всё подряд и страница тормозит")
    moves = re.search(r"@keyframes|animation-timeline|animation\s*:", whole)
    if moves and "prefers-reduced-motion" not in whole:
        problems.append("в стилях есть анимация, но нет prefers-reduced-motion: тем, "
                        "кому движение вредит, страницу надо оставить статичной")
    if re.search(r"outline\s*:\s*(none|0)\b", whole) and not re.search(
            r":focus-visible|:focus-within", whole):
        problems.append("у элементов убрана обводка фокуса (outline: none), а замены "
                        "нет: клавиатурой не видно, где ты находишься (нужен :focus-visible)")
    for page in html_files(root):
        text = page.read_text(encoding="utf-8", errors="replace")
        n = _img_without_size(text)
        if n:
            word = "картинка" if n == 1 else "картинок"
            problems.append(f"{page.relative_to(root).as_posix()}: {n} {word} без width и "
                            "height (или aspect-ratio) — страница будет прыгать при загрузке")
    total = 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS | EXAMPLE_DIRS]
        for name in files:
            if name.lower().endswith(WEIGHT_SUFFIXES):
                try:
                    total += (Path(dirpath) / name).stat().st_size
                except OSError:
                    pass
    if total > BUDGET_BYTES:
        problems.append(f"сайт весит {total / 1e6:.1f} МБ — бюджет 1.5 МБ на страницу с "
                        "ресурсами: сожми картинки (WebP/AVIF) или убери лишнее")
    return problems


# --- Признаки комплаенса (только STAGING и PRODUCTION) --------------------------------
# Бот видит страницу, а не юридическую достаточность: он говорит «признак не найден»,
# а не «нарушение закона». Источники правил — в HANDOVER (раздел v37).
TRACKERS = ("googletagmanager.com", "google-analytics.com", "gtag(", "doubleclick.net",
            "connect.facebook.net", "fbq(", "static.hotjar.com", "clarity.ms",
            "analytics.tiktok.com", "snap.licdn.com", "youtube.com/embed",
            "google.com/maps/embed", "maps.googleapis.com")
# Шрифты и стили с чужого сервера: браузер посетителя сам идёт туда, и адрес посетителя
# (IP) попадает третьей стороне. Лечится копией шрифта на своём сайте, баннер не нужен.
EXTERNAL_FONTS = ("fonts.googleapis.com", "fonts.gstatic.com", "use.typekit.net",
                  "fast.fonts.net", "use.fontawesome.com", "kit.fontawesome.com")
BANNER_SIGNS = ("cookiebot", "onetrust", "cookieinformation", "usercentrics",
                "cookie-banner", "cookie-consent", "cookiebanner", "consent-banner",
                "cookieconsent", "samtykke-banner", "informasjonskapsler-banner")
PRIVACY_LINK = re.compile(r"personvern|privacy|конфиденц|персональн|политик\w+\s+обработки",
                          re.I)
PERSONAL_FIELD = re.compile(r"e-?mail|epost|e-post|tel|phone|telefon|navn|name|имя|"
                            r"почт|телефон", re.I)
ORG_NUMBER = re.compile(r"org(?:\.|anisasjons)?\s*(?:nr|nummer)\b|\b\d{3}\s?\d{3}\s?\d{3}\s*mva\b|"
                        r"орг\.?\s*номер|\bОГРН\b", re.I)
TERMS_LINK = re.compile(r"angrerett|vilk[åa]r|salgsbetingelser|условия|возврат|"
                        r"withdrawal|terms", re.I)


class _Signs(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.form_personal = 0       # формы, где просят имя, почту или телефон
        self._form_fields: list[bool] | None = None
        self.anchors: list[tuple[str, str]] = []   # (href, текст)
        self._a: list | None = None
        self.text = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._form_fields = []
        if tag in ("input", "textarea", "select") and self._form_fields is not None:
            kind = (a.get("type") or "text").lower()
            if kind in ("email", "tel") or PERSONAL_FIELD.search(
                    " ".join([a.get("name") or "", a.get("id") or "",
                              a.get("autocomplete") or "", a.get("placeholder") or ""])):
                self._form_fields.append(True)
        if tag == "a":
            self._a = [a.get("href") or "", ""]

    def handle_endtag(self, tag):
        if tag == "form" and self._form_fields is not None:
            self.form_personal += 1 if self._form_fields else 0
            self._form_fields = None
        if tag == "a" and self._a is not None:
            self.anchors.append((self._a[0], self._a[1]))
            self._a = None

    def handle_data(self, data):
        self.text += data + " "
        if self._a is not None:
            self._a[1] += data


def check_compliance(root: Path, mode: str = "DEMO") -> list[str]:
    """Признаки того, что сайт честно обращается с данными посетителей. В DEMO молчит."""
    if mode == "DEMO":
        return []
    problems: list[str] = []
    pages = html_files(root)
    all_text, has_org, has_terms = [], False, False
    for page in pages:
        rel = page.relative_to(root).as_posix()
        raw = page.read_text(encoding="utf-8", errors="replace")
        low = raw.lower()
        signs = _Signs()
        signs.feed(raw)
        all_text.append(signs.text)
        has_org = has_org or bool(ORG_NUMBER.search(signs.text))
        has_terms = has_terms or any(TERMS_LINK.search(h + " " + t) for h, t in signs.anchors)
        if signs.form_personal and not any(PRIVACY_LINK.search(h + " " + t)
                                           for h, t in signs.anchors):
            problems.append(f"{rel}: форма просит имя, почту или телефон, а ссылки на "
                            "политику конфиденциальности (personvernerklæring) не найдено — "
                            "человеку должно быть сказано, кто и зачем хранит его данные")
        fonts = sorted({f for f in EXTERNAL_FONTS if f in low})
        if fonts:
            problems.append(f"{rel}: шрифты или иконки грузятся с чужого сервера "
                            f"({', '.join(fonts)}), и адрес посетителя уходит третьей стороне. "
                            "Скачай файлы шрифта в проект и подключи через @font-face "
                            "(проверь лицензию шрифта: самостоятельный хостинг разрешён не везде)")
        found = sorted({t for t in TRACKERS if t in low})
        if found and not any(b in low for b in BANNER_SIGNS):
            problems.append(f"{rel}: подключено {', '.join(found)} (ставит cookies или "
                            "передаёт данные третьим лицам), а признака окна согласия не "
                            "найдено — по ekomloven § 3-15 согласие нужно до включения")
    if mode == "PRODUCTION" and pages and not has_org:
        problems.append("на сайте не найдено ни организационного номера, ни слов «org.nr» — "
                        "для коммерческого сайта данные компании обычно стоят в подвале "
                        "(проверь у юриста, нужно ли это именно этому сайту)")
    if (root / PRODUCTS_FILE).is_file() and not has_terms:
        problems.append("есть каталог товаров, а страницы или ссылки с условиями покупки и "
                        "правом отказа (angrerett) не найдено")
    return problems


IMAGES_FILE = "IMAGES.md"
RASTER = (".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif")
MODES = ("DEMO", "STAGING", "PRODUCTION")
# Откуда нельзя брать картинки: у фото на картах и в поиске чужие авторы и права.
BAD_IMAGE_SOURCES = ("google maps", "google карт", "google images", "google фото",
                     "гугл карт", "гугл фото", "google.com/maps")
# Паспорт: `- путь | источник | право | sha256:… | автор:… | дата:… | ии:да/нет`.
# Ключевые ячейки отличаем от «источника» и «права» по имени поля.
PASSPORT_KEY = re.compile(r"^(sha256|автор|дата|ии|ai)\s*[:=]\s*(.*)$", re.I)


def file_sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def image_passport(cells: list[str]) -> tuple[list[str], dict[str, str]]:
    """Ячейки записи → (источник и право по порядку, поля паспорта по ключам)."""
    plain, keyed = [], {}
    for c in cells:
        m = PASSPORT_KEY.match(c)
        if m:
            key = "ии" if m.group(1).lower() == "ai" else m.group(1).lower()
            keyed[key] = m.group(2).strip().strip("`")
        elif c:
            plain.append(c)
    return plain, keyed


def check_images(root: Path, mode: str = "DEMO",
                 approved: "set[str] | None" = None) -> list[str]:
    """Каждая растровая картинка записана в IMAGES.md — это её паспорт.

    Запись агента доказательством происхождения не является: бот не знает, правда ли
    «снято владельцем». Поэтому он проверяет то, что проверить можно: запись есть,
    источник и право названы, фото не с карт и не из поиска Google, а SHA-256 в
    записи совпадает с файлом (запись не устарела после замены картинки). В закрытом
    демо этого достаточно. Вне демо SHA, автор, дата и признак ИИ обязательны, а в
    PRODUCTION каждый снимок ещё и должен быть подтверждён владельцем (/images ok):
    подтверждение хранит бот, а не репозиторий, поэтому агент его не подделает.
    SVG, нарисованный кодом, сюда не относится.
    """
    images = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS | EXAMPLE_DIRS]
        for name in files:
            if name.lower().endswith(RASTER):
                images.append((Path(dirpath) / name).relative_to(root).as_posix())
    if not images:
        return []
    f = root / IMAGES_FILE
    if not f.is_file():
        return [f"нет {IMAGES_FILE}: для каждой картинки нужна строка "
                f"`- путь | источник | право` ({images[0]} и др.)" if len(images) > 1 else
                f"нет {IMAGES_FILE}: для картинки {images[0]} нужна строка "
                "`- путь | источник | право`"]
    records: dict[str, list[str]] = {}
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith(("-", "*")) or "|" not in line:
            continue
        cells = [c.strip().strip("`") for c in line.lstrip("-* ").split("|")]
        records[cells[0].lower()] = cells[1:]
    problems = []
    for rel in sorted(images):
        cells = records.get(rel.lower())
        if cells is None:
            problems.append(f"{IMAGES_FILE}: нет записи про {rel}")
            continue
        plain, keyed = image_passport(cells)
        if len(plain) < 2:
            problems.append(f"{IMAGES_FILE}: у {rel} не указаны источник и право")
        elif any(bad in " ".join(plain).lower() for bad in BAD_IMAGE_SOURCES):
            problems.append(f"{IMAGES_FILE}: {rel} взята с карт или из поиска Google — "
                            "права на неё у других людей, такое фото на сайт не берём")
        real = file_sha256(root / rel)
        said = keyed.get("sha256", "").lower()
        if said and said != real:
            problems.append(f"{IMAGES_FILE}: у {rel} SHA-256 в записи не совпадает с файлом — "
                            "картинку заменили, а паспорт не обновили")
        if mode == "DEMO":
            continue
        if not said:
            problems.append(f"{IMAGES_FILE}: у {rel} нет sha256:… — в режиме {mode} "
                            "паспорт картинки обязателен")
        if mode == "PRODUCTION":
            for key in ("автор", "дата", "ии"):
                if not keyed.get(key):
                    problems.append(f"{IMAGES_FILE}: у {rel} нет поля {key}:… — для "
                                    "PRODUCTION в паспорте нужны автор, дата и ии:да/нет")
            if keyed.get("ии", "").lower() not in ("", "да", "нет", "yes", "no"):
                problems.append(f"{IMAGES_FILE}: у {rel} поле ии: должно быть «да» или «нет»")
            if approved is None or real not in approved:
                problems.append(f"{IMAGES_FILE}: {rel} не подтверждена владельцем — "
                                "в PRODUCTION её пускает только /images ok")
    return problems


PRODUCTS_FILE = "products.json"


def _price_in_brief(price: float, brief: str) -> bool:
    """Цена из каталога должна стоять в брифе цифрами: так бот не выдумает цену."""
    forms = {str(int(price))} if float(price).is_integer() else {
        str(price), str(price).replace(".", ",")}
    return any(re.search(rf"(?<![\d.,]){re.escape(f)}(?:[.,]0+)?(?![\d])", brief)
               for f in forms)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.casefold()).strip()


def brief_rows(brief: str) -> list[tuple[str, str]]:
    """Строки товаров из брифа «название | цена | фото | описание»: (название, поле цены).

    Строка считается товарной, только если в поле цены есть цифры: заголовок
    бланка («цена числом») и обычный текст с вертикальной чертой сюда не попадают.
    """
    rows = []
    for line in brief.splitlines():
        line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line)
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 2 and parts[0] and re.search(r"\d", parts[1]):
            rows.append((parts[0], parts[1]))
    return rows


def _price_of_product(name: str, price: float, rows: list[tuple[str, str]]) -> bool | None:
    """Цена товара сверяется со СВОЕЙ строкой брифа, а не с любым числом в нём.

    None — такого товара в строках брифа нет; True/False — цена совпала или нет.
    Название сравниваем без регистра и лишних пробелов; допускаем, что одно
    содержит другое («Каска» и «Каска М35»), и тогда годится любая из подходящих
    строк. Перестановка цен между двумя разными товарами так не пройдёт.
    """
    n = _norm(name)
    mine = [field for row, field in rows
            if _norm(row) == n or (_norm(row) and (_norm(row) in n or n in _norm(row)))]
    if not mine:
        return None
    return any(_price_in_brief(price, field) for field in mine)


def check_shop(root: Path) -> list[str]:
    """Каталог магазина. Нет products.json — это не магазин, проверять нечего.

    Для витрины важнее всего три вещи: у товара есть имя и цена, картинка и ссылка
    на оплату настоящие, а цена не придумана агентом — она обязана стоять в BRIEF.md,
    то есть быть словами владельца.
    """
    f = root / PRODUCTS_FILE
    if not f.is_file():
        return []
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        return [f"{PRODUCTS_FILE}: не читается как JSON ({e})"]
    items = data.get("products") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        return [f"{PRODUCTS_FILE}: нет ни одного товара"]
    brief_file = root / "BRIEF.md"
    brief = brief_file.read_text(encoding="utf-8") if brief_file.is_file() else None
    rows = brief_rows(brief) if brief is not None else []
    problems, seen = [], set()
    for i, it in enumerate(items, 1):
        if not isinstance(it, dict):
            problems.append(f"{PRODUCTS_FILE}: товар {i} — не объект")
            continue
        name = it.get("name")
        label = f"товар {i}" + (f" «{name}»" if isinstance(name, str) and name.strip() else "")
        if not isinstance(name, str) or not name.strip():
            problems.append(f"{PRODUCTS_FILE}: {label} без названия")
        price = it.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
            problems.append(f"{PRODUCTS_FILE}: {label} без цены (нужно число больше нуля)")
        elif rows and isinstance(name, str) and name.strip():
            # В брифе есть строки товаров: цена привязана к названию.
            match = _price_of_product(name, price, rows)
            if match is None:
                problems.append(f"{PRODUCTS_FILE}: {label}: такого товара нет в строках "
                                "BRIEF.md — название и цену придумывать нельзя")
            elif not match:
                problems.append(f"{PRODUCTS_FILE}: {label}: цена {price} не совпадает с ценой "
                                "этого товара в BRIEF.md")
        elif brief is not None and not _price_in_brief(price, brief):
            problems.append(f"{PRODUCTS_FILE}: {label}: цены {price} нет в BRIEF.md — "
                            "цену выдумывать нельзя")
        pid = it.get("id")
        if pid is not None:
            if pid in seen:
                problems.append(f"{PRODUCTS_FILE}: {label}: повторяется id {pid!r}")
            seen.add(pid)
        img = it.get("image")
        if img:
            if is_local(str(img)):
                if not (root / unquote(str(img).split("#")[0].split("?")[0])).exists():
                    problems.append(f"{PRODUCTS_FILE}: {label}: картинки {img} нет в проекте")
            elif not str(img).startswith("https://"):
                problems.append(f"{PRODUCTS_FILE}: {label}: картинка не по https")
        pay = it.get("pay_url")
        if pay and not str(pay).startswith("https://"):
            problems.append(f"{PRODUCTS_FILE}: {label}: ссылка на оплату не по https")
    return problems


def check(root: Path, form_url: str | None = None, mode: str = "DEMO",
          approved: "set[str] | None" = None) -> list[str]:
    pages = html_files(root)
    if not pages:
        return ["В проекте нет ни одного .html — проверять нечего"]
    problems = []
    for page in pages:
        problems += check_page(page, root, form_url, mode)
    problems += check_shop(root)
    problems += check_design(root)
    problems += check_forbidden(root)
    problems += check_images(root, mode, approved)
    problems += check_junk(root)
    problems += check_quality(root)
    problems += check_compliance(root, mode)
    return problems


def main(argv: list[str]) -> int:
    """webcheck.py [папка] [--form АДРЕС | --no-form] [--mode DEMO|STAGING|PRODUCTION] [--approved sha,…]"""
    args = list(argv[1:])
    form_url: str | None = None
    if "--no-form" in args:
        args.remove("--no-form")
        form_url = ""
    if "--form" in args:
        i = args.index("--form")
        form_url = args[i + 1] if i + 1 < len(args) else ""
        del args[i:i + 2]
    mode = "DEMO"
    if "--mode" in args:
        i = args.index("--mode")
        mode = (args[i + 1] if i + 1 < len(args) else "").upper()
        del args[i:i + 2]
        if mode not in MODES:
            print(f"Режим {mode or '(пусто)'} неизвестен: нужен один из {', '.join(MODES)}")
            return 2
    approved: set[str] | None = None
    if "--approved" in args:
        i = args.index("--approved")
        raw = args[i + 1] if i + 1 < len(args) else ""
        del args[i:i + 2]
        approved = {x.strip().lower() for x in raw.split(",") if x.strip()}
    root = Path(args[0] if args else ".").resolve()
    problems = check(root, form_url, mode, approved)
    pages = len(html_files(root))
    # Первая строка всегда начинается одинаково — «Проверка сайта: N страниц…»:
    # по ней бот узнаёт, сколько страниц проверено. Это вес проверки сайта, так
    # же как число выполненных тестов — вес проверки кода.
    head = f"Проверка сайта: {pages} {plural(pages, 'страница', 'страницы', 'страниц')}"
    if problems:
        n = len(problems)
        print(f"{head}, {n} {plural(n, 'замечание', 'замечания', 'замечаний')}")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"{head}, замечаний нет")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
