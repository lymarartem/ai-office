"""Ждём проверки GitHub перед автомержем (v49).

Бот гоняет тесты сам, но это он проверяет сам себя. Если в репозитории есть CI
и независимое ревью (claude-review), автомерж ждёт их итога на том самом коммите,
который собирается влить. Красное, «отменено», «нужно действие» или не дождались —
не мёржим, решает человек.
"""
from __future__ import annotations

import asyncio
import time

GOOD = {"success", "skipped", "neutral"}

PASS, FAIL, PENDING, NONE = "pass", "fail", "pending", "none"


def verdict(runs: list[dict]) -> tuple[str, str]:
    """Итог по списку проверок и пояснение для человека."""
    if not runs:
        return NONE, "проверок нет"
    bad = [r["name"] for r in runs
           if r.get("status") == "completed" and r.get("conclusion") not in GOOD]
    if bad:
        return FAIL, "не прошли: " + ", ".join(sorted(set(bad)))
    waiting = [r["name"] for r in runs if r.get("status") != "completed"]
    if waiting:
        return PENDING, "идут: " + ", ".join(sorted(set(waiting)))
    return PASS, "все зелёные: " + ", ".join(sorted({r["name"] for r in runs}))


async def wait(fetch, *, timeout: float, grace: float, interval: float,
               sleep=asyncio.sleep, clock=time.monotonic) -> tuple[str, str]:
    """Опрашивает fetch() (синхронный, в отдельном потоке), пока проверки не закончатся.

    grace — сколько ждать появления первых проверок: сразу после открытия PR
    GitHub их ещё не создал, и «проверок нет» в первую секунду ничего не значит.
    Нет их и после grace — в репозитории просто нет CI (NONE).
    Сбой запроса к GitHub не валит ожидание: пробуем ещё, пока не выйдет время.
    """
    start = clock()
    last = (PENDING, "ещё не начались")
    while True:
        try:
            runs = await asyncio.to_thread(fetch)
            last = verdict(runs)
        except Exception as e:  # noqa: BLE001 — сеть моргнула, это не провал проверок
            last = (PENDING, f"GitHub не ответил: {e}")
        state = last[0]
        elapsed = clock() - start
        if state in (PASS, FAIL):
            return last
        if state == NONE and elapsed >= grace:
            return last
        if elapsed >= timeout:
            return FAIL, "не дождался проверок за " + f"{int(timeout // 60)} мин ({last[1]})"
        await sleep(interval)
