"""Запуск: python -m office"""
import logging
import shutil
import sys

from office.config import load
from office.bot import OfficeBot
from office.lock import AlreadyRunning, SingleInstance


QUIET_LOGGERS = ("httpx", "httpcore", "telegram.ext.Updater", "telegram.request")


def quiet_token_logs() -> None:
    """httpx пишет в лог полный URL запроса, а в нём лежит токен бота.
    Поднимаем уровень этих логгеров, чтобы токен не попадал в консоль и скриншоты."""
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    quiet_token_logs()
    cfg = load()
    if missing := cfg.missing():
        print("❌ В .env не заданы: " + ", ".join(missing), file=sys.stderr)
        return 1
    tools = ("git", "docker") if cfg.sandbox == "docker" else ("git", cfg.agent_cmd.split()[0])
    for tool in tools:
        if not shutil.which(tool):
            print(f"❌ Не найдена программа: {tool}", file=sys.stderr)
            return 1
    try:
        lock = SingleInstance(cfg.workspace / "office.lock")
        lock.acquire()
    except AlreadyRunning as e:
        print(f"❌ {e}", file=sys.stderr)
        return 1
    try:
        OfficeBot(cfg).build().run_polling()
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
