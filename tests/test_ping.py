import asyncio
from types import SimpleNamespace

from office.bot import HELP, OfficeBot
from office.config import Settings


def _bot() -> OfficeBot:
    return OfficeBot(Settings(telegram_token="123:abc", owner_id=1,
                              github_token="t", github_repo="o/r"))


def test_ping_command_registered():
    app = _bot().build()
    names = set()
    for handlers in app.handlers.values():
        for h in handlers:
            names |= {str(c) for c in getattr(h, "commands", None) or ()}
    assert "ping" in names
    assert "/ping" in HELP


def test_ping_replies_pong():
    replies = []

    async def reply_text(text, **_):
        replies.append(text)

    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply_text))
    asyncio.run(_bot().cmd_ping(update, None))
    assert replies == ["pong"]
