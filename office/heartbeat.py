"""Признак жизни: бот отмечается в файле, сторож этот файл читает.

Мёртвый бот со стороны Telegram неотличим от живого: сообщения доставляются,
галочки стоят, ответов нет. 7 декабря так и вышло — процесс умер в 21:42, заметили
в 21:46, и только потому, что человек сидел рядом и ждал ответа.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

NAME = "heartbeat.json"
# Как часто бот отмечается. Чаще смысла нет: цикл опроса крутится раз в секунду,
# а писать на диск раз в секунду — зря изнашивать его.
BEAT_EVERY = 10.0
# После какого молчания считаем, что бот не жив. Запас на полный прогон задачи не
# нужен: отметка ставится в цикле опроса, а он крутится независимо от работы агента.
STALE_AFTER = 90.0
# С v44 отметку пишет отдельная фоновая задача, а не цикл задач: при обрыве связи
# с Telegram цикл ждёт с нарастающей паузой до минуты, плюс таймаут запроса, — и
# сторож дважды (15.12 01:51, 17.12 23:02) поднимал ложное «завис» на ровном
# месте. Отметка теперь значит «процесс и его event loop живы», а время последнего
# шага цикла задач идёт в ней отдельным полем loop_at. Цикл задач считаем
# застрявшим, только если он молчит дольше этого: переподключение к Telegram
# укладывается в минуты, а настоящий застрявший шаг — это надолго.
LOOP_STALE_AFTER = 900.0
# На Windows переименование поверх файла, который в этот миг читает сторож или
# антивирус, падает с «Отказано в доступе». Это не поломка, а гонка на доли секунды:
# повторяем, а не роняем шаг цикла задач (так было 12 декабря, три раза).
REPLACE_TRIES = 6
REPLACE_PAUSE = 0.05


def path_for(workspace: Path) -> Path:
    return Path(workspace) / NAME


def beat(workspace: Path, *, now: float | None = None,
         loop_at: float | None = None) -> Path:
    """Отметиться. Пишем через временный файл: оборванная запись не должна
    превратиться в «сторож не может разобрать отметку и считает бота мёртвым»."""
    target = path_for(workspace)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    data = {"at": now if now is not None else time.time(), "pid": os.getpid()}
    if loop_at is not None:
        data["loop_at"] = loop_at
    tmp.write_text(json.dumps(data), encoding="utf-8")
    for attempt in range(REPLACE_TRIES):
        try:
            os.replace(tmp, target)
            return target
        except PermissionError:
            time.sleep(REPLACE_PAUSE * (attempt + 1))
    # Не вышло: пишем прямо в файл. Запись не атомарная, но она крошечная, а сторож
    # терпит битую отметку (читает её как «нет отметки» и ждёт следующую).
    try:
        target.write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")
    except OSError:
        # Пропущенная отметка — не повод ронять работу: если так будет долго, сторож
        # увидит молчание старше STALE_AFTER и сам перезапустит бота.
        logger.warning("Отметка о жизни не записана: файл занят")
    return target


def read(workspace: Path) -> dict | None:
    try:
        return json.loads(path_for(workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def age(workspace: Path, *, now: float | None = None) -> float | None:
    """Сколько секунд назад бот отмечался. None, если отметки нет вовсе."""
    data = read(workspace)
    if not data or not isinstance(data.get("at"), (int, float)):
        return None
    return (now if now is not None else time.time()) - data["at"]


def loop_lag(workspace: Path, *, now: float | None = None) -> float | None:
    """Сколько секунд назад цикл задач делал шаг. None — отметка старого вида."""
    data = read(workspace)
    if not data or not isinstance(data.get("loop_at"), (int, float)):
        return None
    return (now if now is not None else time.time()) - data["loop_at"]


def is_stale(workspace: Path, *, now: float | None = None,
             limit: float = STALE_AFTER, loop_limit: float = LOOP_STALE_AFTER) -> bool:
    seconds = age(workspace, now=now)
    if seconds is None or seconds > limit:
        return True
    lag = loop_lag(workspace, now=now)
    return lag is not None and lag > loop_limit
