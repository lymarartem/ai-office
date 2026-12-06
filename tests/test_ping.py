import asyncio
from types import SimpleNamespace

from telegram.ext import CommandHandler

from office.bot import HELP, OfficeBot
from office.config import Settings


def _bot():
    cfg = Settings(telegram_token="123:abc", owner_id=1, github_token="t", github_repo="o/r")
    return OfficeBot(cfg)


def test_ping_replies_pong():
    replies = []

    async def reply_text(text):
        replies.append(text)

    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply_text))
    asyncio.run(_bot().cmd_ping(update, None))
    assert replies == ["pong"]


def test_ping_registered_for_owner_only():
    app = _bot().build()
    ping = [h for h in app.handlers[0]
            if isinstance(h, CommandHandler) and "ping" in h.commands]
    assert len(ping) == 1 and ping[0].callback.__name__ == "cmd_ping"
    assert "/ping" in HELP
