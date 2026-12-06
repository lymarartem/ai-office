import asyncio
from types import SimpleNamespace

from telegram.ext import CommandHandler

from office.bot import HELP, OfficeBot
from office.config import Settings


def _bot() -> OfficeBot:
    return OfficeBot(Settings(telegram_token="1:a", owner_id=1, github_token="t",
                              github_repo="o/r"))


def test_ping_replies_pong():
    replies = []

    async def reply_text(text):
        replies.append(text)

    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply_text))
    asyncio.run(_bot().cmd_ping(update, None))
    assert replies == ["pong"]


def test_ping_handler_registered_for_owner_only():
    app = _bot().build()
    handlers = [h for group in app.handlers.values() for h in group
                if isinstance(h, CommandHandler) and "ping" in h.commands]
    assert len(handlers) == 1
    assert handlers[0].filters is not None


def test_ping_in_help():
    assert "/ping" in HELP
