"""Проверка статического сайта вместо тестов.

У репозитория с лендингом нет папки tests/, поэтому воркер не мог сказать «зелено»,
и кнопка Merge не появлялась никогда. Этот модуль — «тесты» для сайта: он ловит
ровно то, что агент оставляет чаще всего — битые ссылки, пустой заголовок,
забытый lorem ipsum и отсутствие адаптива.

Запускается отдельным процессом, без импорта office:
    python office/webcheck.py <папка>
Код возврата 0 — порядок, 1 — есть нарушения.
"""
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__"}
PLACEHOLDERS = ("lorem ipsum", "placeholder text", "вставьте текст", "ваш текст здесь",
                "todo:", "fixme", "coming soon…")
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

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self._in_title = True
        if tag == "html" and a.get("lang"):
            self.lang = a["lang"]
        if tag == "meta" and a.get("name", "").lower() == "viewport":
            self.has_viewport = True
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
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        found += [Path(dirpath) / f for f in filenames if f.lower().endswith((".html", ".htm"))]
    return sorted(found)


def check_page(path: Path, root: Path) -> list[str]:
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

    if page.images_without_alt:
        problems.append(f"{rel}: {page.images_without_alt} картинок без alt — "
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


def check(root: Path) -> list[str]:
    pages = html_files(root)
    if not pages:
        return ["В проекте нет ни одного .html — проверять нечего"]
    problems = []
    for page in pages:
        problems += check_page(page, root)
    return problems


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".").resolve()
    problems = check(root)
    pages = len(html_files(root))
    if problems:
        print(f"Проверка сайта: {len(problems)} замечаний на {pages} страницах")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"Проверка сайта: {pages} страниц, замечаний нет")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
