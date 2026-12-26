"""v44: отметка о жизни не зависит от связи с Telegram.

Живой повод: ложные «завис» 15.12 01:51 и 17.12 23:02 — оба раза в логе
NetworkError Telegram. Цикл задач ждал переподключения с паузой до минуты,
отметку ставил он же, и сторож видел молчание дольше 90 секунд.
"""
import asyncio
import time

from office import heartbeat
from office.config import Settings
from office.watchdog import Watchdog


def test_loop_at_is_written_and_read(tmp_path):
    heartbeat.beat(tmp_path, now=1000.0, loop_at=990.0)
    assert heartbeat.loop_lag(tmp_path, now=1000.0) == 10.0
    assert not heartbeat.is_stale(tmp_path, now=1000.0)


def test_old_style_beat_has_no_loop_lag(tmp_path):
    heartbeat.beat(tmp_path, now=1000.0)
    assert heartbeat.loop_lag(tmp_path, now=1000.0) is None
    assert not heartbeat.is_stale(tmp_path, now=1050.0)


def test_telegram_outage_of_a_few_minutes_is_not_stuck(tmp_path):
    """Цикл задач ждёт сеть 5 минут, фоновая отметка свежая — это не зависание."""
    heartbeat.beat(tmp_path, now=1300.0, loop_at=1000.0)
    assert not heartbeat.is_stale(tmp_path, now=1305.0)


def test_loop_silent_for_long_is_stuck(tmp_path):
    heartbeat.beat(tmp_path, now=2000.0, loop_at=2000.0 - heartbeat.LOOP_STALE_AFTER - 1)
    assert heartbeat.is_stale(tmp_path, now=2000.0)


def test_dead_process_still_stale_by_the_short_limit(tmp_path):
    heartbeat.beat(tmp_path, now=1000.0, loop_at=1000.0)
    assert heartbeat.is_stale(tmp_path, now=1000.0 + heartbeat.STALE_AFTER + 1)


def test_watchdog_names_a_stuck_loop_separately(tmp_path, monkeypatch):
    cfg = Settings(workspace=tmp_path)
    dog = Watchdog(cfg)
    said = []
    monkeypatch.setattr(dog, "tell", lambda text: said.append(text) or True)
    monkeypatch.setattr(dog, "bot_is_running", lambda: True)
    now = 10_000.0
    heartbeat.beat(tmp_path, now=now, loop_at=now - 1200)
    assert dog.step(now) == "stuck-reported"
    assert "цикл задач стоит уже 20 мин" in said[0]


def test_beat_loop_keeps_beating_while_the_task_loop_waits(tmp_path, monkeypatch):
    from office import bot as bot_module
    monkeypatch.setattr(heartbeat, "BEAT_EVERY", 0.01)
    b = bot_module.OfficeBot.__new__(bot_module.OfficeBot)
    b.cfg = Settings(workspace=tmp_path)
    b._last_tick = time.time() - 300  # цикл задач «ждёт сеть» уже 5 минут
    b._last_beat = 0.0

    async def go():
        t = asyncio.create_task(b._beat_loop())
        await asyncio.sleep(0.1)
        t.cancel()
    asyncio.run(go())
    assert heartbeat.age(tmp_path) < 5
    assert 290 < heartbeat.loop_lag(tmp_path) < 400
    assert not heartbeat.is_stale(tmp_path)
