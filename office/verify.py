"""Чем проверять проект: определяется по самому репозиторию, а не настройкой на всех.

До этого команда проверки была одна на весь бот (`pytest` по умолчанию). Для сайта
подставлялся webcheck, для всего остального — pytest. Значит Node-проект запускал
pytest и падал, Go-проект падал, а проект без тестов не мог позеленеть никогда.

Проверка — это то, на чём держатся гейт и приёмка: без неё «готово» подтверждать
нечем. Поэтому определять её надо по проекту, а не надеяться на одну настройку.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Check:
    kind: str      # короткое имя для человека: pytest, npm, go, site…
    cmd: str       # что запускать; пусто у site — там свой проверяльщик
    why: str       # по какому признаку опознали, чтобы решение можно было оспорить

    @property
    def is_site(self) -> bool:
        return self.kind == "site"


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _npm_test(repo: Path) -> str | None:
    """Скрипт test из package.json, если он настоящий.

    `npm init` кладёт заглушку, которая печатает «no test specified» и падает.
    Принять её за проверку — значит считать красным всё подряд.
    """
    scripts = _json(repo / "package.json").get("scripts")
    if not isinstance(scripts, dict):
        return None
    test = scripts.get("test")
    if not isinstance(test, str) or not test.strip():
        return None
    return None if "no test specified" in test.lower() else "npm test"


def _has_python_tests(repo: Path) -> bool:
    tests = repo / "tests"
    if tests.is_dir() and any(tests.rglob("test_*.py")):
        return True
    return any(repo.glob("test_*.py")) or any(repo.glob("*_test.py"))


def _has_html(repo: Path) -> bool:
    return any(repo.glob("**/*.html")) or any(repo.glob("**/*.htm"))


def detect(repo: Path) -> Check | None:
    """Чем проверять этот репозиторий. None — опознать не вышло, решает владелец."""
    repo = Path(repo)
    if cmd := _npm_test(repo):
        return Check("npm", cmd, "в package.json есть скрипт test")
    if (repo / "go.mod").exists():
        return Check("go", "go test ./...", "есть go.mod")
    if (repo / "Cargo.toml").exists():
        return Check("cargo", "cargo test", "есть Cargo.toml")
    if _has_python_tests(repo):
        return Check("pytest", "python -m pytest -q", "есть тесты Python")
    if (repo / "pyproject.toml").exists() or (repo / "setup.cfg").exists():
        return Check("pytest", "python -m pytest -q", "проект Python")
    if (repo / "composer.json").exists():
        return Check("composer", "composer test", "есть composer.json")
    if _has_html(repo):
        return Check("site", "", "html без тестов")
    return None


def describe(check: Check | None) -> str:
    if check is None:
        return ("проверку определить не вышло. Задай её командой /verify <команда> — "
                "без проверки Merge останется закрытым")
    if check.is_site:
        return "статический сайт, проверяю разметку и ссылки"
    return f"{check.cmd}  ({check.why})"
