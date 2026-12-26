"""Потолок на блокирующие шаги цикла задач.

22:51 седьмого декабря бот отвечал на команды, но задач больше не брал. Цикл
ждал поток, который не собирался завершаться. Эти тесты сторожат то, что такой
поток больше не может подвесить цикл навсегда.
"""
import asyncio
import pathlib
import sys
import threading
import time

import pytest

from office import offthread


def test_normal_call_passes_through():
    assert asyncio.run(offthread.run(lambda a, b: a + b, 2, 3, what="сложение")) == 5


def test_a_hanging_call_raises_instead_of_waiting_forever():
    started = time.monotonic()
    with pytest.raises(offthread.StepStalled):
        asyncio.run(offthread.run(time.sleep, 30, what="зависшая запись", limit=0.2))
    assert time.monotonic() - started < 5, "ждали дольше потолка"


def test_the_message_names_the_step_and_the_usual_cause():
    with pytest.raises(offthread.StepStalled) as caught:
        asyncio.run(offthread.run(time.sleep, 30, what="отметка о жизни", limit=0.2))
    text = str(caught.value)
    assert "отметка о жизни" in text
    assert "OneDrive" in text, "владельцу нужна причина, а не только факт"


def test_the_original_exception_still_arrives():
    """Потолок не должен проглатывать настоящие ошибки."""
    def boom():
        raise ValueError("сломалось")

    with pytest.raises(ValueError, match="сломалось"):
        asyncio.run(offthread.run(boom, what="шаг"))


def test_a_stalled_step_is_explained_in_words():
    from office.bot import explain
    text = explain(offthread.StepStalled("взятие задачи из базы", 30))
    assert "взятие задачи из базы" in text
    assert "StepStalled" not in text, "владельцу имя класса не нужно"


def test_the_abandoned_thread_is_not_killed_and_we_say_so():
    """Честная оговорка в документации должна соответствовать поведению."""
    done = threading.Event()

    def slow():
        time.sleep(0.6)
        done.set()

    with pytest.raises(offthread.StepStalled):
        asyncio.run(offthread.run(slow, what="медленный шаг", limit=0.1))
    assert done.wait(3), "поток должен продолжать работу, мы лишь перестали его ждать"


def test_a_hanging_step_does_not_delay_the_event_loop():
    """Имя честное: это про общий пул, а не про демона.

    `asyncio.run` при выходе дожидается пул `asyncio.to_thread`, и один
    зависший шаг добавлял минуту к каждому прогону. Свойство «процесс вообще
    может завершиться» внутри процесса не наблюдаемо — его проверяет
    test_a_hanging_thread_does_not_keep_the_process_alive, запуском настоящего.
    """
    started = time.monotonic()

    async def scenario():
        with pytest.raises(offthread.StepStalled):
            await offthread.run(time.sleep, 30, what="зависшая запись", limit=0.2)

    asyncio.run(scenario())
    assert time.monotonic() - started < 5, "выход ждал зависший поток"


SCRIPT = """
import asyncio, sys, time
sys.path.insert(0, %r)
from office import offthread

async def main():
    try:
        await offthread.run(time.sleep, 30, what="зависшая запись", limit=0.1)
    except offthread.StepStalled:
        pass

asyncio.run(main())
"""


def test_a_hanging_thread_does_not_keep_the_process_alive(tmp_path):
    """Проверяется выходом настоящего процесса, а не возвратом asyncio.run.

    Обычный поток держит интерпретатор при выходе, и бот с зависшей записью не
    завершился бы вовсе — сторож увидел бы процесс, который не умирает. Внутри
    одного процесса это свойство не наблюдаемо: тест, который пытался, спокойно
    проходил и с daemon=False.
    """
    import subprocess
    script = tmp_path / "exit_check.py"
    root = str(pathlib.Path(__file__).resolve().parent.parent)
    script.write_text(SCRIPT % root, encoding="utf-8")
    started = time.monotonic()
    proc = subprocess.run([sys.executable, str(script)], capture_output=True,
                          text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    assert time.monotonic() - started < 10, "процесс дожидался зависший поток"


def test_threads_are_named_so_a_stack_dump_is_readable():
    seen = []

    def peek():
        seen.append(threading.current_thread().name)

    asyncio.run(offthread.run(peek, what="взятие задачи из базы"))
    assert seen == ["office:взятие задачи из базы"]


def _settled(quiet: float = 0.8, give_up: float = 6.0) -> int:
    """Счётчик брошенных шагов, когда он перестал меняться.

    Он глобальный: потоки соседних тестов (time.sleep на доли секунды) договаривают
    в любой момент, в том числе посреди этого теста, и `before + 1` тогда сравнивалось
    с уже уменьшившимся числом. Раньше это был «плавающий» тест, падавший в полном
    прогоне под нагрузкой. Ждём, пока чужие потоки договорят, и только потом меряем.
    """
    last, since, start = offthread.abandoned(), time.time(), time.time()
    while time.time() - start < give_up:
        time.sleep(0.05)
        now = offthread.abandoned()
        if now != last:
            last, since = now, time.time()
        elif time.time() - since >= quiet:
            break
    return last


def test_a_finished_step_holds_nothing():
    """Шаг, уложившийся в потолок, в счёт брошенных не попадает."""
    before = offthread.abandoned()
    assert asyncio.run(offthread.run(lambda: 1, what="быстрый шаг")) == 1
    assert offthread.abandoned() == before


def test_a_dropped_step_is_counted_until_its_thread_finishes():
    """Пока поток брошенного шага жив, он числится: именно он держит блокировку.

    Второе утверждение так же важно, как первое. Счётчик, который только растёт,
    через сутки остановит цикл на ровном месте, и это будет выглядеть как новая
    поломка, а не как защита.
    """
    release = threading.Event()
    before = _settled()
    with pytest.raises(offthread.StepStalled):
        asyncio.run(offthread.run(release.wait, 10, what="медленный шаг", limit=0.1))
    assert offthread.abandoned() == before + 1, "брошенный шаг не посчитан"
    release.set()
    for _ in range(200):
        if offthread.abandoned() == before:
            break
        time.sleep(0.02)
    assert offthread.abandoned() == before, "поток договорил, а счётчик его не отпустил"
