"""Сторож: замечает, что бот не жив, поднимает его и сообщает владельцу.

Запуск: python -m office.watchdog

Главное ограничение, сознательное: **сторож не убивает бота.** Он поднимает его
только тогда, когда замок свободен — то есть прежнего процесса точно нет. Если бот
жив, но перестал отмечаться (завис), сторож пишет владельцу и больше ничего не делает.
Сторож, решающий сам, что рабочий процесс пора снять, опаснее отсутствия сторожа:
ошибётся он тихо, а потеряет работу целиком.
"""
from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

from office import heartbeat, updater as upd
from office.config import Settings, load
from office.lock import SingleInstance

logger = logging.getLogger(__name__)

CHECK_EVERY = 15.0
# Не поднимаем бота чаще, чем раз в эти секунды: если он падает сразу после старта,
# бесконечный перезапуск сожжёт токены и завалит владельца сообщениями.
RESTART_COOLDOWN = 120.0
MAX_RESTARTS = 5
# Отметка старше этого — бот не упал только что, его давно нет: сторож запустили руками
# (watchdog.bat) или ноутбук проспал ночь. Это старт, а не сбой, и лимит перезапусков
# он не тратит. Свежая отметка (минуты) — настоящее падение, как и раньше.
COLD_START_AFTER = 600.0


class Watchdog:
    def __init__(self, cfg: Settings, *, check_every: float = CHECK_EVERY,
                 updater: "upd.Updater | None" = None):
        self.cfg = cfg
        self._checks_warned = False
        self.updater = updater  # v50: самообновление; None — выключено (и в тестах)
        self.check_every = check_every
        self.restarts = 0
        # None, а не 0.0: «ни разу не перезапускал» — это отдельное состояние, а не
        # «перезапускал в эпоху Unix». С нулём проверка задержки держалась только на
        # том, что настоящее время — большое число.
        self.last_restart: float | None = None
        self.reported_stuck = False

    # --- наблюдение ---

    def bot_is_running(self) -> bool:
        """Занят ли замок. Занят — значит процесс бота жив."""
        lock = SingleInstance(self.cfg.workspace / "office.lock")
        try:
            lock.acquire()
        except Exception:  # noqa: BLE001 — занятый замок и есть ответ
            return True
        lock.release()
        return False

    def verdict(self, now: float | None = None) -> str:
        """`ok`, `dead` (процесса нет) или `stuck` (процесс есть, но молчит)."""
        stale = heartbeat.is_stale(self.cfg.workspace, now=now)
        if not stale:
            return "ok"
        return "stuck" if self.bot_is_running() else "dead"

    # --- действия ---

    def may_restart(self, now: float | None = None) -> bool:
        now = now if now is not None else time.time()
        if self.restarts >= MAX_RESTARTS:
            return False
        if self.last_restart is None:
            return True
        return now - self.last_restart >= RESTART_COOLDOWN

    def restart(self, now: float | None = None) -> bool:
        """Поднять бота заново. Процесс отвязывается от сторожа: умрёт сторож —
        бот продолжит работать."""
        if not self.may_restart(now):
            return False
        kwargs = {"creationflags": 0x00000008} if sys.platform == "win32" else {
            "start_new_session": True}
        subprocess.Popen([sys.executable, "-m", "office"],
                         cwd=str(Path(__file__).resolve().parent.parent), **kwargs)
        self.restarts += 1
        self.last_restart = now if now is not None else time.time()
        return True

    def tell(self, text: str) -> bool:
        """Сообщение владельцу напрямую через API: своего бота у сторожа нет,
        да и поднимать второго клиента ради одной строки незачем."""
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{self.cfg.telegram_token}/sendMessage",
                json={"chat_id": self.cfg.owner_id, "text": text}, timeout=15)
            return r.status_code == 200
        except requests.RequestException:
            logger.warning("Не смог сообщить владельцу", exc_info=True)
            return False

    # --- один шаг наблюдения ---

    def spawn_bot(self) -> None:
        """Запуск бота без счётчиков перезапусков: для самообновления это не сбой."""
        kwargs = {"creationflags": 0x00000008} if sys.platform == "win32" else {
            "start_new_session": True}
        subprocess.Popen([sys.executable, "-m", "office"],
                         cwd=str(Path(__file__).resolve().parent.parent), **kwargs)

    def ci_green(self, sha: str) -> bool:
        """Все проверки GitHub по коммиту закончились успешно (и они вообще есть)."""
        try:
            r = requests.get(
                f"https://api.github.com/repos/{self.cfg.github_repo}/commits/{sha}/check-runs",
                headers={"Authorization": f"Bearer {self.cfg.github_token}",
                         "Accept": "application/vnd.github+json"},
                params={"per_page": 100}, timeout=30)
            if r.status_code in (401, 403, 404) and not self._checks_warned:
                # Тихо ждать вечно хуже всего: скажем один раз, чего не хватает.
                self._checks_warned = True
                self.tell("⚠️ Самообновление: GitHub не даёт прочитать проверки CI "
                          f"(HTTP {r.status_code}). Токену бота нужен доступ "
                          "Checks: Read-only к репозиторию бота.")
            if r.status_code != 200:
                return False
            runs = r.json().get("check_runs", [])
        except (requests.RequestException, ValueError):
            return False
        return bool(runs) and all(
            x.get("status") == "completed" and x.get("conclusion") in ("success", "skipped",
                                                                       "neutral")
            for x in runs)

    def fresh_since(self, since: float) -> bool:
        data = heartbeat.read(self.cfg.workspace) or {}
        try:
            return float(data.get("at", 0)) >= since
        except (TypeError, ValueError):
            return False

    def step(self, now: float | None = None) -> str:
        if self.updater is not None:
            self.updater.step()
            if self.updater.busy:
                # Бота мы сами попросили выйти или только что подняли новую версию:
                # обычная логика «нет бота — поднять» здесь помешала бы.
                return "updating"
        state = self.verdict(now)
        if state == "ok":
            self.reported_stuck = False
            return "ok"
        if state == "stuck":
            if not self.reported_stuck:
                self.reported_stuck = True
                age = heartbeat.age(self.cfg.workspace, now=now)
                if age is not None and age <= heartbeat.STALE_AFTER:
                    # Процесс отмечается, а цикл задач стоит: бот отвечает на
                    # команды, но работу не берёт.
                    lag = heartbeat.loop_lag(self.cfg.workspace, now=now) or 0
                    self.tell(f"⚠️ AI Office жив, но цикл задач стоит уже "
                              f"{int(lag // 60)} мин. Сам я его не трогаю — посмотри лог: "
                              f"{self.cfg.workspace / 'office.log'}")
                else:
                    self.tell("⚠️ AI Office не отмечается уже больше минуты, но процесс жив. "
                              "Похоже, завис. Сам я его не трогаю — посмотри лог: "
                              f"{self.cfg.workspace / 'office.log'}")
                return "stuck-reported"
            return "stuck"
        age = heartbeat.age(self.cfg.workspace, now=now)
        if (age is None or age > COLD_START_AFTER) and self.restarts == 0 \
                and self.last_restart is None:
            # Раньше этот запуск писал «не отвечал, перезапуск 1 из 5» и тратил лимит:
            # владелец видел аварию там, где просто запустили сторожа.
            if self.restart(now):
                self.restarts -= 1
                self.tell("▶️ AI Office не был запущен, сторож его запустил. "
                          "Это старт, не сбой.")
                return "started"
        if self.restart(now):
            self.tell(f"🔁 AI Office не отвечал и был поднят заново "
                      f"(перезапуск {self.restarts} из {MAX_RESTARTS}). "
                      f"Причина в {self.cfg.workspace / 'crash.log'}, если она записана.")
            return "restarted"
        if self.restarts >= MAX_RESTARTS:
            self.tell("🛑 AI Office падает снова и снова, больше поднимать не буду. "
                      f"Смотри {self.cfg.workspace / 'crash.log'}.")
            self.restarts += 1  # сообщаем один раз, дальше молчим
        return "giving-up"

    def run(self, stop: threading.Event | None = None) -> None:
        """Крутится, пока не попросят остановиться.

        `stop` нужен не только тестам: сторож без выключателя невозможно погасить
        иначе как убив процесс, а тест, который его запускает, оставлял бы вечный
        поток на весь прогон — он и засорил рабочий лог 7 декабря.
        """
        logger.info("Сторож следит за %s", self.cfg.workspace)
        while stop is None or not stop.is_set():
            try:
                self.step()
            except Exception:  # noqa: BLE001 — сторож не имеет права падать
                logger.exception("Шаг сторожа не удался")
            if stop is not None:
                stop.wait(self.check_every)
            else:
                time.sleep(self.check_every)


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load()
    if missing := cfg.missing():
        print("❌ В .env не заданы: " + ", ".join(missing), file=sys.stderr)
        return 1
    dog = Watchdog(cfg)
    if upd.enabled():
        repo = Path(__file__).resolve().parent.parent
        dog.updater = upd.Updater(
            repo=repo, workspace=cfg.workspace, run=upd.git_runner(repo),
            ci_green=dog.ci_green, bot_running=dog.bot_is_running,
            start_bot=dog.spawn_bot, tell=dog.tell, fresh_since=dog.fresh_since)
        logger.info("Самообновление включено (выключить: AUTO_UPDATE=0)")
    dog.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
