"""Какая сборка запущена.

Версии на ноуте ставятся копированием файлов, без коммитов, поэтому хеш git
ничего не говорит. Отпечаток считаем по самим файлам office/: один и тот же код
даёт один и тот же отпечаток на любой машине. Переводы строк приводим к \n,
иначе Windows (CRLF) и Linux (LF) дали бы разные отпечатки одного кода.
"""
from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

VERSION = "v49"
OFFICE_DIR = Path(__file__).resolve().parent


def fingerprint(folder: Path = OFFICE_DIR) -> str:
    """Первые 10 знаков sha256 по всем .py в папке, в порядке путей."""
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*.py"), key=lambda p: p.relative_to(folder).as_posix()):
        if "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(folder).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()[:10]


@lru_cache(maxsize=1)
def build() -> str:
    """Строка для /health и лога: «v43 · 1a2b3c4d5e». Считается один раз за запуск:
    код, загруженный в память, после старта не меняется, даже если файлы заменили."""
    return f"{VERSION} · {fingerprint()}"
