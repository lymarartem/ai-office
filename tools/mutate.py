"""Проверка тестов мутацией: ломаем защиту и смотрим, краснеет ли тест.

Гоняет весь набор, а не выбранные по имени тесты. Выбор по имени трижды подряд
указывал не на тот тест, мутация «выживала», и это читалось как непокрытый код —
то есть инструмент проверки врал убедительнее, чем отсутствие инструмента.
Полный прогон дороже на полминуты и не ошибается.

Пойманной считается только мутация, на которой упал тест (код pytest 1).
Таймаут, сломанный импорт или сбой самого pytest — не «тест поймал», а «прогон
не состоялся»; их легко принять за успех, поэтому они идут отдельной строкой.
Перед мутациями набор гоняется один раз как есть: если он красный и без
мутаций, любая мутация выглядела бы пойманной.

Запуск:  python tools/mutate.py mutations.json [--timeout 600]
Формат:  [{"file": "office/x.py", "old": "...", "new": "...", "why": "..."}]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys

PYTEST = [sys.executable, "-m", "pytest", "-q", "--no-header", "-x", "-p", "no:cacheprovider"]

CAUGHT, SURVIVED, TIMEOUT, BROKEN, NOT_APPLIED = (
    "поймана", "ВЫЖИЛА", "ТАЙМАУТ", "ПРОГОН СЛОМАН", "НЕ ПРИМЕНЕНА")


def verdict(returncode: int | None) -> str:
    """Что значит итог прогона. None — прогон не уложился во время."""
    if returncode is None:
        return TIMEOUT
    if returncode == 0:
        return SURVIVED
    if returncode == 1:
        return CAUGHT
    # 2 — прервано (в том числе ошибка сбора: мутация сломала импорт),
    # 3 — внутренняя ошибка, 4 — ошибка вызова, 5 — тестов не найдено.
    return BROKEN


def run_suite(timeout: int) -> int | None:
    try:
        return subprocess.run(PYTEST, capture_output=True, text=True,
                              timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        return None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", default="mutations.json")
    ap.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args(argv)

    base = run_suite(args.timeout)
    if base != 0:
        print(f"Набор красный ещё до мутаций (код {base}). Сначала почини его — "
              "иначе любая мутация выглядела бы пойманной.")
        return 2

    mutations = json.loads(pathlib.Path(args.path).read_text(encoding="utf-8"))
    bad: list[tuple[str, str]] = []
    for m in mutations:
        target = pathlib.Path(m["file"])
        original = target.read_text(encoding="utf-8")
        hits = original.count(m["old"])
        if hits != 1:
            result = NOT_APPLIED
            print(f"  {result:<14} {m['why']}: вхождений {hits}, нужно одно")
        else:
            target.write_text(original.replace(m["old"], m["new"]), encoding="utf-8")
            try:
                result = verdict(run_suite(args.timeout))
            finally:
                target.write_text(original, encoding="utf-8")
            print(f"  {result:<14} {m['why']}")
        if result != CAUGHT:
            bad.append((result, m["why"]))
    if bad:
        print(f"\nНе поймано тестом: {len(bad)} из {len(mutations)}")
        for result, why in bad:
            print(f"  [{result}] {why}")
        return 1
    print(f"\nВсе {len(mutations)} мутации пойманы.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
