"""Запуск: python -m office"""
import logging
import shutil
import sys

from office.config import load
from office.bot import OfficeBot


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load()
    if missing := cfg.missing():
        print("❌ В .env не заданы: " + ", ".join(missing), file=sys.stderr)
        return 1
    for tool in ("git", cfg.agent_cmd.split()[0]):
        if not shutil.which(tool):
            print(f"❌ Не найдена программа: {tool}", file=sys.stderr)
            return 1
    OfficeBot(cfg).build().run_polling()
    return 0


if __name__ == "__main__":
    sys.exit(main())
