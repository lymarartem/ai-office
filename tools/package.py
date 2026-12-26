"""Сборка архива для передачи наружу.

Архивы v1–v6 собирались руками, и в README остался счётчик «194 passed», когда
тестов было уже 305. Внешний ревьюер это нашёл раньше нас. Цифру в документации
не перечитывает никто, поэтому её должна перечитывать программа.

Скрипт делает три вещи, которых не делала ручная сборка:

1. Прогоняет тесты на распакованной копии, а не в рабочем дереве. Так видно,
   что архив вообще собран целиком и работает сам по себе.
2. Кладёт лог прогона внутрь архива. Заявление о числе тестов перестаёт быть
   заявлением.
3. Сверяет все числа вида «N passed», встреченные в README и HANDOVER, с тем,
   что реально получилось. Расхождение останавливает сборку.

Запуск:  python tools/package.py v7
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "AI_Office_2.0_Developer_Edition"

# Что уезжает наружу. Явный список, а не «всё кроме»: так новый файл с секретом
# не попадёт в архив просто потому, что его забыли внести в .gitignore.
FILES = (
    ".claude/settings.json", ".env.example", ".github/workflows/ci.yml", ".gitignore",
    "CLAUDE.md", "DESIGN_PATTERNS.md", "Dockerfile.agent", "HANDOVER.md", "LICENSE", "README.md", "REBUILD.md",
    "bot.bat", "watchdog.bat",
    "hooks/trim_output.py", "pytest.ini", "requirements.txt", "setup.ps1",
    "tools/mutate.py", "tools/package.py", "tools/design_lock.py",
    "start-watchdog.ps1",
    "office/__init__.py", "office/__main__.py", "office/bot.py", "office/config.py",
    "office/github.py", "office/heartbeat.py", "office/lock.py", "office/proctree.py",
    "office/offthread.py", "office/planner.py", "office/secrets.py", "office/store.py",
    "office/browsercheck.py", "office/design.py", "office/metrics.py", "office/pages.py", "office/ram.py", "office/reviewer.py", "office/testcount.py", "office/verify.py",
    "office/watchdog.py", "office/webcheck.py", "office/worker.py",
    "office/ci_gate.py", "office/eol.py", "office/journal.py", "office/updater.py",
    "office/version.py",
    "tests/conftest.py", "tests/test_offthread.py", "tests/test_office.py",
    "tests/test_planner.py",
    "tests/test_ping.py", "tests/test_secrets.py",
    "tests/test_browsercheck.py", "tests/test_design.py", "tests/test_metrics.py", "tests/test_hardening.py", "tests/test_designlock.py", "tests/test_reviewer.py", "tests/test_testcount.py",
    "tests/test_webcheck.py",
    "tests/test_agent_file_access.py", "tests/test_ci_gate_v49.py", "tests/test_env_isolation.py",
    "tests/test_eol.py", "tests/test_heartbeat_v44.py", "tests/test_journal.py",
    "tests/test_no_lost_tasks.py", "tests/test_selftest.py", "tests/test_token_storage.py",
    "tests/test_updater_v50.py", "tests/test_updater_v51.py", "tests/test_new_projects_v52.py", "tests/test_updater_v53.py", "tests/test_poll_issues_v54.py",
)

# «должно быть 305 passed», «305 passed in 18s» — любое заявление о числе тестов.
CLAIM = re.compile(r"(\d+)\s+passed\b")
DOCS_WITH_CLAIMS = ("README.md", "HANDOVER.md", "REBUILD.md")


def staged(version: str, into: Path) -> Path:
    """Копия, которую и будем проверять. Проверяем именно её, а не рабочее дерево."""
    root = into / NAME
    missing = [name for name in FILES if not (ROOT / name).is_file()]
    if missing:
        raise SystemExit("Нет файлов из списка: " + ", ".join(missing))
    for name in FILES:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    return root


def run_tests(root: Path) -> tuple[int, str]:
    """Прогон на распакованной копии. Возвращает число прошедших и весь вывод."""
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"],
                          cwd=root, capture_output=True, text=True, timeout=1800)
    out = proc.stdout + proc.stderr
    if proc.returncode != 0:
        raise SystemExit("Тесты на копии не прошли, архив не собран:\n" + out[-3000:])
    found = CLAIM.findall(out)
    if not found:
        raise SystemExit("В выводе прогона нет числа прошедших тестов:\n" + out[-2000:])
    return int(found[-1]), out


def is_quoted(line: str, at: int) -> bool:
    """Число внутри «кавычек» — пересказ истории, а не заявление о сборке.

    В HANDOVER есть раздел про то, как в README висело старое число. Цитировать
    прошлую ошибку можно, выдавать её за текущее состояние нельзя.
    """
    return line.count("«", 0, at) > line.count("»", 0, at)


def check_claims(root: Path, passed: int) -> None:
    """Каждое «N passed» в документации должно совпасть с реальным прогоном."""
    wrong = []
    for name in DOCS_WITH_CLAIMS:
        path = root / name
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in CLAIM.finditer(line):
                if is_quoted(line, match.start()) or int(match.group(1)) == passed:
                    continue
                wrong.append(f"{name}:{number}: заявлено {match.group(1)}, "
                             f"на деле {passed}")
    if wrong:
        raise SystemExit("Документация расходится с прогоном:\n  " + "\n  ".join(wrong))


def sweep(root: Path) -> None:
    """Прогон оставляет за собой кеши. В архив уезжает только список FILES
    плюс то, что мы кладём сами, иначе получатель распаковывает чужой мусор."""
    # workspace — рабочее состояние: база задач и журнал. На машине владельца
    # это те самые файлы, с которыми в эту минуту работает бот.
    shutil.rmtree(root / "workspace", ignore_errors=True)
    for junk in ("__pycache__", ".pytest_cache", ".ruff_cache"):
        for path in root.rglob(junk):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
    for path in root.rglob("*.py[co]"):
        path.unlink(missing_ok=True)


def manifest(root: Path, version: str, passed: int) -> None:
    entries = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != "PACKAGING_MANIFEST.json":
            rel = path.relative_to(root).as_posix()
            entries[rel] = {"size": path.stat().st_size,
                            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    (root / "PACKAGING_MANIFEST.json").write_text(json.dumps({
        "version": version, "snapshot": date.today().isoformat(),
        "tests_passed": passed, "tests_log": "regression.log",
        "files": len(entries), "entries": entries,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    version = argv[1]
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        root = staged(version, work)
        passed, log = run_tests(root)
        check_claims(root, passed)
        sweep(root)
        (root / "regression.log").write_text(log, encoding="utf-8")
        manifest(root, version, passed)
        extra = sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                       if p.is_file()) 
        allowed = set(FILES) | {"regression.log", "PACKAGING_MANIFEST.json"}
        if set(extra) - allowed:
            raise SystemExit("В архив попало лишнее: "
                             + ", ".join(sorted(set(extra) - allowed)))
        out = ROOT.parent / f"{NAME}_{version}"
        archive = shutil.make_archive(str(out), "zip", work)
    digest = hashlib.sha256(Path(archive).read_bytes()).hexdigest()
    print(f"{archive}\n{passed} passed на распакованной копии\nSHA-256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
