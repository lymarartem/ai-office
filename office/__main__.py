"""Запуск: python -m office"""
import logging
import logging.handlers
import shutil
import sys
import traceback
from datetime import datetime
from pathlib import Path

from office.config import load
from office.bot import OfficeBot
from office.lock import AlreadyRunning, SingleInstance
from office import version
from office.secrets import redact


QUIET_LOGGERS = ("httpx", "httpcore", "telegram.ext.Updater", "telegram.request")

LOG_NAME = "office.log"
LOG_BYTES = 2 * 1024 * 1024
LOG_KEEP = 3


def setup_logging(workspace: Path) -> Path:
    """Лог на диск, а не только в окно терминала.

    Закрытое окно уносило с собой единственный экземпляр лога: 7 декабря бот умер,
    окно закрыли, и причина пропала вместе с ним. Файл переживает и окно, и перезапуск.
    """
    path = workspace / LOG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=LOG_BYTES, backupCount=LOG_KEEP, encoding="utf-8")
    handler.setFormatter(fmt)
    root = logging.getLogger()
    if root.level > logging.INFO:
        root.setLevel(logging.INFO)
    root.addHandler(handler)
    return path


def log_crash(workspace: Path, error: BaseException) -> Path:
    """Отдельный файл на каждую аварию: трейсбек целиком, не обрезанный ротацией."""
    path = workspace / "crash.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = redact("".join(
        traceback.format_exception(type(error), error, error.__traceback__)))
    when = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"\n===== {when} =====\n{text}")
    return path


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
    log_path = setup_logging(cfg.workspace)
    logging.getLogger(__name__).info("Лог пишется в %s", log_path)
    # Отпечаток считаем при старте: это код, который реально загружен в память.
    logging.getLogger(__name__).info("Сборка %s", version.build())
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
    except BaseException as e:  # noqa: BLE001 — падение надо записать, каким бы оно ни было
        where = log_crash(cfg.workspace, e)
        logging.getLogger(__name__).exception("Бот остановлен аварийно")
        print(f"\n❌ Бот упал. Трейсбек целиком: {where}", file=sys.stderr)
        raise
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
