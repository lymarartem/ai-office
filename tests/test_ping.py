import asyncio
from unittest.mock import AsyncMock, MagicMock

from telegram.ext import CommandHandler

from office.bot import HELP, OfficeBot
from office.config import Settings


def _bot():
    cfg = Settings(telegram_token="123:abc", owner_id=1, github_token="t", github_repo="o/r")
    return OfficeBot(cfg)


def test_ping_replies_pong():
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    asyncio.run(_bot().cmd_ping(update, None))
    update.message.reply_text.assert_awaited_once_with("pong")


def test_ping_handler_registered():
    app = _bot().build()
    handlers = [h for group in app.handlers.values() for h in group]
    ping = [h for h in handlers if isinstance(h, CommandHandler) and "ping" in h.commands]
    assert len(ping) == 1


def test_ping_in_help():
    assert "/ping" in HELP
