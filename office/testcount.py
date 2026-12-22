"""Сколько тестов реально прошло.

Код возврата отвечает на вопрос «упало ли», но не на вопрос «а проверяли ли
вообще». Проект без тестов, в который агент добавил один `assert True`, даёт
ровно тот же зелёный ноль, что и полный прогон. Отличить их можно только по
числу, поэтому мы его вытаскиваем из вывода и показываем владельцу рядом с
галочкой.

Где распознать не вышло — возвращаем None. None означает «не знаю», и это не
повод ни блокировать merge, ни называть проверку состоявшейся.
"""
from __future__ import annotations

import re

# Порядок важен: сначала форматы с явным словом, потом общие.
PATTERNS: tuple[re.Pattern[str], ...] = (
    # pytest: "305 passed in 18.14s", "1 failed, 24 passed in 0.45s"
    re.compile(r"(\d+)\s+passed\b"),
    # jest / vitest: "Tests:  12 passed, 12 total"
    re.compile(r"\btests?:\s+(?:\d+\s+\w+,\s+)*?(\d+)\s+total\b", re.I),
    # mocha: "12 passing"
    re.compile(r"(\d+)\s+passing\b"),
    # cargo: "test result: ok. 12 passed; 0 failed;"
    re.compile(r"test result:.*?(\d+)\s+passed", re.I),
    # встроенный `node --test`. Итог он печатает в двух видах, и какой достанется
    # — решает версия Node и то, куда направлен вывод: TAP-подобный «# pass 12»
    # и spec-репортер «ℹ pass 12». Мы знали только первый, и на машине владельца
    # счёт молчал, хотя тесты шли: Node там отдал второй.
    re.compile(r"^\s*[#ℹ]\s*pass\s+(\d+)\s*$", re.M),
)

# `go test -v` итога не печатает вовсе, поэтому строки считаем сами. Только с
# начала строки: подтесты go печатает с отступом, и считать их значит завысить
# число, а завышенное число хуже отсутствующего — на него полагаются.
GO_PASS = re.compile(r"^--- PASS:", re.M)

# Прогон состоялся, но не проверил ничего. Для pytest это ещё и код возврата 5.
NOTHING_RAN: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bno tests ran\b", re.I),
    re.compile(r"\bno tests found\b", re.I),
    re.compile(r"\bcollected 0 items\b", re.I),
    re.compile(r"\btests:\s+0\s+total\b", re.I),
    re.compile(r"\b0\s+passing\b", re.I),
    re.compile(r"\[no test files\]", re.I),
)


# Итог с упавшими: раннер запустился и дошёл до конца. Только целые итоговые
# строки, а не слово «failed» где угодно: оно бывает и в ошибке запуска.
FAILED_VERDICT: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:=+ )?[1-9]\d* failed\b.* in [\d.]+s", re.M),            # pytest
    re.compile(r"^\s*tests:\s+(?:\d+\s+\w+,\s+)*?[1-9]\d*\s+failed\b", re.I | re.M),  # jest
    re.compile(r"^\s*[1-9]\d*\s+failing\b", re.M),                            # mocha
    re.compile(r"^\s*[#ℹ]\s*fail\s+[1-9]\d*\s*$", re.M),                      # node --test
    re.compile(r"^test result: FAILED\.", re.M),                               # cargo
    re.compile(r"^--- FAIL:", re.M),                                           # go
)


def has_verdict(out: str) -> bool:
    """Раннер отчитался об упавших тестах, то есть тесты точно запускались."""
    return any(p.search(out or "") for p in FAILED_VERDICT)


def ran_nothing(out: str) -> bool:
    """Прямое заявление инструмента, что проверять было нечего."""
    return any(p.search(out) for p in NOTHING_RAN)


def count(out: str) -> int | None:
    """Число прошедших тестов, или None если формат незнаком.

    Берём последнее совпадение: у `go test ./...` и у многопакетных прогонов
    итог печатается в конце, а ранние строки относятся к отдельным пакетам.
    """
    if not out:
        return None
    if ran_nothing(out):
        return 0
    for pattern in PATTERNS:
        found = pattern.findall(out)
        if found:
            try:
                return int(found[-1])
            except ValueError:
                return None
    if go := len(GO_PASS.findall(out)):
        return go
    return None


def describe(passed: bool | None, ran: int | None) -> str:
    """Человеческая строчка о весе проверки, а не только о её исходе."""
    if passed is None:
        return ""
    if ran is None:
        return "число тестов определить не вышло"
    if ran == 0:
        return "прогон состоялся, но не выполнил ни одного теста"
    return "выполнен" + ("" if ran % 10 == 1 and ran % 100 != 11 else "о") + \
        f" {ran} {plural(ran)}"


SITE_PAGES = re.compile(r"^Проверка сайта: (\d+) страниц", re.M)


def pages_checked(output: str) -> int | None:
    """Сколько страниц проверил webcheck, по его первой строке. None — не нашли."""
    found = SITE_PAGES.search(output or "")
    return int(found.group(1)) if found else None


def check_line(passed: bool | None, ran: int | None, output: str = "",
               site: bool = False) -> str:
    """Одна строка об исходе проверки — для сообщения владельцу и для PR разом.

    Раньше их было две, по копии в боте и в исполнителе, и обе говорили
    «тесты прошли» даже про лендинг, у которого тестов нет: прошла проверка
    страниц, а строка намекала, что тесты были, но их не сосчитали. Система
    говорила о себе неправду — пусть и мелкую.
    """
    if site:
        head = {True: "✅ проверка страниц прошла", False: "❌ проверка страниц не прошла",
                None: "⚪ страницы не проверялись"}[passed]
        pages = pages_checked(output)
        if passed is not None and pages is not None:
            head += f" — {pages} {plural(pages, 'страница', 'страницы', 'страниц')}"
        return head
    head = {True: "✅ тесты прошли", False: "❌ тесты упали",
            None: "⚪ тесты не прогонялись"}[passed]
    weight = describe(passed, ran)
    return f"{head} — {weight}" if weight else head


def plural(n: int, one: str = "тест", few: str = "теста", many: str = "тестов") -> str:
    """Форма слова по числу: 1 тест, 2 теста, 5 тестов, 11 тестов.

    Правило одно на всю систему. Второй такой же разбор по последним цифрам,
    написанный рядом, рано или поздно разойдётся с этим в краю диапазона — а
    «2 замечаний» в сообщении владельцу выглядит как недоделка, потому что ею и
    является.
    """
    if 11 <= n % 100 <= 14:
        return many
    last = n % 10
    if last == 1:
        return one
    if 2 <= last <= 4:
        return few
    return many
