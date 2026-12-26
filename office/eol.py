"""Переводы строк в изменениях агента — как принято в репозитории (v44).

Живой повод: agency-site хранит файлы с CRLF, а агент писал новые файлы с LF.
Задача #27 пришла с пунктом приёмки «Файлы с CRLF — не сделано»: перевести
файл агенту нечем (sed и unix2dos ему закрыты, и правильно), Merge из-за этого
блокировался. Это работа не для агента, а для системы: она одна видит, как
устроен репозиторий, и делает это до тестов, чтобы проверялось то, что уйдёт.

Правило:
- файл был в базовом коммите → его стиль из базы;
- новый файл → стиль, которого в репозитории больше (по `git ls-files --eol`);
- не трогаем: двоичные файлы, файлы с правилом в .gitattributes (git сам),
  репозиторий без явного большинства.
"""
from __future__ import annotations

from pathlib import Path

CRLF, LF = "crlf", "lf"


def style(data: bytes) -> str | None:
    """Какой перевод строк в тексте преобладает. None — строк нет или поровну."""
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    if crlf > lf:
        return CRLF
    if lf > crlf:
        return LF
    return None


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:8000]


def convert(data: bytes, to: str) -> bytes:
    flat = data.replace(b"\r\n", b"\n")
    return flat.replace(b"\n", b"\r\n") if to == CRLF else flat


def parse_ls_eol(raw: str) -> dict[str, tuple[str, str]]:
    """`git ls-files --eol`: путь → (стиль в индексе, атрибуты).

    Строка: `i/crlf  w/crlf  attr/                 \tpath`."""
    out: dict[str, tuple[str, str]] = {}
    for line in raw.splitlines():
        if "\t" not in line:
            continue
        info, path = line.split("\t", 1)
        index = next((p[2:] for p in info.split() if p.startswith("i/")), "")
        # атрибуты могут содержать пробел: «attr/text eol=lf»
        attr = info.split("attr/", 1)[1].strip() if "attr/" in info else ""
        out[path] = (index, attr)
    return out


def majority(files: dict[str, tuple[str, str]], skip: set[str]) -> str | None:
    """Стиль большинства текстовых файлов репозитория (без только что изменённых).

    «Большинство» — явное: вдвое больше другого. Иначе не трогаем ничего."""
    crlf = sum(1 for p, (i, _) in files.items() if p not in skip and i == CRLF)
    lf = sum(1 for p, (i, _) in files.items() if p not in skip and i == LF)
    if crlf and crlf >= 2 * lf:
        return CRLF
    if lf and lf >= 2 * crlf:
        return LF
    return None


def plan(changed: list[str], base_styles: dict[str, str | None],
         files: dict[str, tuple[str, str]]) -> dict[str, str]:
    """Какой стиль нужен каждому изменённому файлу. Чистая функция, без диска."""
    repo = majority(files, set(changed))
    want: dict[str, str] = {}
    for path in changed:
        if files.get(path, ("", ""))[1]:
            continue  # правило в .gitattributes — переводы делает git
        target = base_styles.get(path) if path in base_styles else repo
        if target:
            want[path] = target
    return want


def apply(repo_dir: Path, want: dict[str, str]) -> list[str]:
    """Перевести файлы на диске. Возвращает пути, которые пришлось поправить.

    Смешанный файл (часть строк CRLF, часть LF) тоже приводится к одному стилю."""
    fixed = []
    for path, target in want.items():
        file = Path(repo_dir) / path
        try:
            data = file.read_bytes()
        except OSError:
            continue
        if is_binary(data) or b"\n" not in data:
            continue
        new = convert(data, target)
        if new != data:
            file.write_bytes(new)
            fixed.append(path)
    return fixed
