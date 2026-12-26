"""Метрики работы AI Office по журналу событий.

Считаем только то, что записано. Что не записано, называем «неизвестно» и
в доли не берём: задача без записи исхода не успех и не провал.

Главная оговорка: статус задачи `done` значит «агент открыл PR», а не «задача
сделана». Сделанной считаем влитую, и знаем это только по событиям merged и
auto-merged. Влитое руками на GitHub мимо бота, правки владельца в PR и
подправленный вручную результат здесь не видны: пока PR ждёт решения, он
стоит в «ждут», а не в успехах.
"""
from __future__ import annotations

from office.store import (ACTIVE, AUTO_MERGED, BUSY_DETAIL, CANCELLED, CLAIMED, COST, DONE,
                          EXHAUSTED, MERGED, PR_BLOCKED, PR_CLOSED, PR_OPEN)

MIN_TASKS = 5  # меньше этого доля — анекдот, и мы так и пишем

OWNER_RETRY = "по просьбе владельца"


def classify(task: dict) -> dict:
    """Один разбор одной задачи по её событиям. Чистая функция, без базы."""
    events = task["events"]
    kinds = [e["kind"] for e in events]
    claims = (kinds.count(CLAIMED)
              - sum(1 for e in events if e["kind"] == "failed" and e["detail"] == BUSY_DETAIL))
    merged = MERGED in kinds or AUTO_MERGED in kinds
    closed = PR_CLOSED in kinds
    retried = any(e["kind"] == "queued" and OWNER_RETRY in e["detail"] for e in events)
    blocked = PR_BLOCKED in kinds
    status = task["status"]
    if merged:
        outcome = "merged"
    elif closed or status == EXHAUSTED:
        outcome = "rejected"
    elif status == CANCELLED:
        outcome = "cancelled"
    elif status in ACTIVE:
        outcome = "active"
    elif status == DONE and PR_OPEN in kinds:
        outcome = "waiting"
    else:
        outcome = "unknown"  # done без записи исхода: задача старше журнала исходов
    intervention = retried or closed or blocked
    costs = [e["usd"] for e in events if e["kind"] == COST and e["usd"] and e["usd"] > 0]
    return {
        "outcome": outcome,
        "attempts": max(claims, 0),
        "intervention": intervention,
        "first_pass": outcome == "merged" and claims == 1 and not intervention,
        "cost": sum(costs) if costs else None,
    }


def _share(num: int, den: int) -> dict:
    return {"n": den, "value": (num / den) if den else None, "count": num,
            "enough": den >= MIN_TASKS}


def compute(tasks: list[dict]) -> dict:
    """Четыре метрики и размеры выборок, на которых они стоят."""
    rows = [classify(t) for t in tasks]
    by = {k: sum(1 for r in rows if r["outcome"] == k)
          for k in ("merged", "rejected", "waiting", "active", "cancelled", "unknown")}
    resolved = [r for r in rows if r["outcome"] in ("merged", "rejected")]
    observed = [r for r in rows if r["outcome"] in ("merged", "rejected", "waiting")]
    priced = [r for r in observed if r["cost"] is not None]
    priced_resolved = [r for r in resolved if r["cost"] is not None]
    priced_merged = sum(1 for r in priced_resolved if r["outcome"] == "merged")
    total_resolved_cost = sum(r["cost"] for r in priced_resolved)
    return {
        "tasks": len(rows),
        "outcomes": by,
        "completion": _share(by["merged"], len(resolved)),
        "first_pass": _share(sum(1 for r in resolved if r["first_pass"]), len(resolved)),
        "intervention": _share(sum(1 for r in observed if r["intervention"]), len(observed)),
        "cost": {
            "n": len(priced),
            "per_task": (sum(r["cost"] for r in priced) / len(priced)) if priced else None,
            "per_merged": (total_resolved_cost / priced_merged) if priced_merged else None,
            "merged_n": priced_merged,
            "resolved_n": len(priced_resolved),
            "unknown": len(observed) - len(priced),
            "enough": len(priced) >= MIN_TASKS,
        },
    }


def _pct(m: dict) -> str:
    if not m["n"]:
        return "нет данных"
    text = f"{round(m['value'] * 100)}% ({m['count']} из {m['n']})"
    return text + ("" if m["enough"] else f" ⚠ мало данных (нужно от {MIN_TASKS})")


def report(m: dict) -> str:
    """Текст для /stats. Каждая строка несёт свою выборку."""
    if not m["tasks"]:
        return "Задач ещё не было — считать нечего."
    o = m["outcomes"]
    lines = [
        f"Окно: последние {m['tasks']} задач — влито {o['merged']}, отклонено {o['rejected']}, "
        f"ждут решения {o['waiting']}, в работе {o['active']}, отменено {o['cancelled']}, "
        f"исход неизвестен {o['unknown']}.",
        "",
        f"Task Completion: {_pct(m['completion'])}",
        "  влито ÷ (влито + отклонено); ждущие, активные, отменённые и неизвестные не в счёте",
        f"First-Pass Success: {_pct(m['first_pass'])}",
        "  влито с одной попытки и без вмешательства ÷ те же завершённые",
        f"Human Intervention: {_pct(m['intervention'])}",
        "  /retry, закрытый PR или заблокированный Merge ÷ задачи с известным исходом "
        "(включая ждущие). Merge на зелёном PR не считается",
    ]
    c = m["cost"]
    if not c["n"]:
        lines.append("Cost per Task: нет данных (цена попыток ещё не записывалась)")
    else:
        text = f"${c['per_task']:.2f} за задачу (n={c['n']})"
        if c["per_merged"] is not None:
            text += (f" · ${c['per_merged']:.2f} за влитую "
                     f"(все траты ÷ {c['merged_n']} влитых, n={c['resolved_n']})")
        if c["unknown"]:
            text += f" · цена неизвестна у {c['unknown']}"
        if not c["enough"]:
            text += f" ⚠ мало данных (нужно от {MIN_TASKS})"
        lines.append(f"Cost per Task: {text}")
    lines += ["",
              "Не видно отсюда: влитое руками на GitHub и правки владельца внутри PR."]
    return "\n".join(lines)
