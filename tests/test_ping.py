import asyncio
from types import SimpleNamespace

from telegram.ext import CommandHandler

from office.bot import HELP, OfficeBot
from office.config import Settings


def _bot() -> OfficeBot:
    return OfficeBot(Settings(telegram_token="123:abc", owner_id=1,
                              github_token="t", github_repo="o/r"))


class FakeMessage:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **_):
        self.replies.append(text)


def test_cmd_ping_replies_pong():
    msg = FakeMessage()
    asyncio.run(_bot().cmd_ping(SimpleNamespace(message=msg), None))
    assert msg.replies == ["pong"]


def test_ping_handler_registered_owner_only():
    app = _bot().build()
    handlers = [h for group in app.handlers.values() for h in group
                if isinstance(h, CommandHandler) and "ping" in h.commands]
    assert len(handlers) == 1 and handlers[0].filters is not None


def test_help_mentions_ping():
    assert "/ping" in HELP
