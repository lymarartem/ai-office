"""Выполнение блокирующих операций с потолком по времени.

Цикл задач состоит из `await asyncio.to_thread(...)`: SQLite, запросы к GitHub,
запись отметки о жизни. Ни одна из этих операций не обязана завершиться. Запись
в папку, которую в этот момент синхронизирует OneDrive, может встать на минуты;
SQLite может ждать чужую блокировку; сокет может висеть без таймаута.

Корутина, ждущая такой поток, не завершается никогда. Цикл задач при этом
замирает целиком, а бот продолжает отвечать на команды из другого обработчика —
снаружи он выглядит полностью исправным. Ровно так выглядело 22:51 седьмого
декабря.

Потолок превращает зависание в обычное исключение, а с исключением цикл уже
умеет обращаться: записать в журнал, сказать владельцу, подождать и продолжить.

Отменить поток нельзя: по таймауту мы перестаём его ждать, но сам он продолжает
работать. Это сознательный размен — один подвисший поток против мёртвого цикла
задач, и бесконтрольно их не наберётся, потому что после сбоя цикл уходит в
растущую паузу.

Поэтому же здесь не `asyncio.to_thread`. Тот работает через общий пул, а выход
из процесса этот пул дожидается: один зависший поток не давал бы боту
завершиться вообще. Получилась бы та же болезнь, только на выходе, и сторож
увидел бы процесс, который не умирает. Свой поток-демон интерпретатор при
выходе просто бросает.

Поток на вызов дороже пула, но вызовов тут единицы в секунду, а цена ошибки —
замерший цикл.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable, TypeVar

T = TypeVar("T")

# Хватает с запасом для SQLite и для файла на локальном диске. Сетевые вызовы
# задают свой предел: у GitHub бывает медленный ответ, и рвать его на тридцатой
# секунде значит ломать рабочий случай ради несуществующего.
DEFAULT_LIMIT = 30.0
NETWORK_LIMIT = 120.0

# Брошенный шаг продолжает работать и может держать за собой то, из-за чего он и
# встал: блокировку SQLite, файл в синхронизируемой папке. Поток мы отменить не
# можем, но можем знать их число — и перестать брать новые задачи, когда их
# становится много. Молча накапливать их хуже, чем остановиться и сказать.
_abandoned = 0
_lock = threading.Lock()


def abandoned() -> int:
    """Сколько шагов брошено по потолку и всё ещё занимают поток."""
    with _lock:
        return _abandoned


class StepStalled(Exception):
    """Операция не уложилась в отведённое время и была брошена."""

    def __init__(self, what: str, limit: float) -> None:
        self.what = what
        self.limit = limit
        super().__init__(
            f"Шаг «{what}» не ответил за {limit:g} с и был брошен. "
            "Так выглядит зависшая запись на диск или заблокированная база. "
            "Если workspace лежит в папке под синхронизацией (OneDrive, "
            "Dropbox), вынеси его оттуда.")


async def run(fn: Callable[..., T], *args: Any, what: str,
              limit: float | None = None) -> T:
    """Выполнить fn в отдельном потоке, но ждать его не дольше limit.

    Потолок берётся из модуля в момент вызова, а не из значения по умолчанию:
    значения по умолчанию вычисляются при объявлении функции, и тогда DEFAULT_LIMIT
    нельзя было бы ни подменить в тесте, ни вынести в настройки.
    """
    global _abandoned
    limit = DEFAULT_LIMIT if limit is None else limit
    loop = asyncio.get_running_loop()
    done: asyncio.Future[T] = loop.create_future()
    # Учёт идёт под одним замком с обеих сторон: поток может договорить ровно в
    # тот миг, когда истекает потолок, и без замка счётчик уехал бы навсегда.
    state = {"over": False, "counted": False}

    def give_up() -> None:
        global _abandoned
        with _lock:
            if not state["over"]:
                state["over"] = state["counted"] = True
                _abandoned += 1

    def finished() -> None:
        global _abandoned
        with _lock:
            state["over"] = True
            if state["counted"]:
                state["counted"] = False
                _abandoned -= 1

    def deliver(setter: str, value: Any) -> None:
        # Ждать уже могли перестать: за время работы потока таймаут мог сработать,
        # а цикл — закрыться. И то и другое штатно, ронять поток на этом незачем.
        if not done.done():
            getattr(done, setter)(value)

    def worker() -> None:
        try:
            result = fn(*args)
        except BaseException as exc:  # noqa: BLE001 — переносим ошибку как есть
            payload = ("set_exception", exc)
        else:
            payload = ("set_result", result)
        finished()
        try:
            loop.call_soon_threadsafe(deliver, *payload)
        except RuntimeError:
            pass  # цикл закрылся раньше, чем поток договорил

    threading.Thread(target=worker, name=f"office:{what}", daemon=True).start()
    try:
        return await asyncio.wait_for(done, limit)
    except asyncio.TimeoutError as exc:
        give_up()
        raise StepStalled(what, limit) from exc
