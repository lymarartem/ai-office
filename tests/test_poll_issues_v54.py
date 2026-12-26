"""v54: задачи, заведённые прямо в GitHub, бот берёт без перезапуска."""
import asyncio
from types import SimpleNamespace

from office.bot import OfficeBot
from office.config import Settings


class GH:
    def __init__(self):
        self.issues, self.calls = [], 0

    def open_agent_issues(self, label="agent", repo=None, **kw):
        self.calls += 1
        return self.issues

    def has_open_pr(self, branch):
        return False


class TG:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, **kw):
        self.sent.append(text)


def _bot(tmp_path):
    bot = OfficeBot(Settings(telegram_token="1:a", owner_id=1, github_token="t",
                             github_repo="o/r", workspace=tmp_path))
    bot.gh = GH()
    bot.store.add_project("o/site", "main")
    bot.store.set_active("o/site")
    return bot, SimpleNamespace(bot=TG())


def test_new_github_issue_is_queued_without_restart(tmp_path):
    bot, app = _bot(tmp_path)
    bot._issues_polled = 0
    bot.gh.issues = [{"number": 19, "title": "Главная", "body": "b"}]
    asyncio.run(bot._poll_issues(app))
    assert bot.store.known("o/site", 19)
    assert "#19" in app.bot.sent[-1]


def test_poll_is_rate_limited_and_quiet_when_nothing_new(tmp_path):
    bot, app = _bot(tmp_path)
    bot._issues_polled = 0
    asyncio.run(bot._poll_issues(app))
    asyncio.run(bot._poll_issues(app))
    assert bot.gh.calls == 1 and app.bot.sent == []


def test_known_issue_is_not_queued_twice(tmp_path):
    bot, app = _bot(tmp_path)
    bot.gh.issues = [{"number": 19, "title": "Главная", "body": "b"}]
    bot._issues_polled = 0
    asyncio.run(bot._poll_issues(app))
    bot._issues_polled = 0
    asyncio.run(bot._poll_issues(app))
    assert len(app.bot.sent) == 1


def test_github_failure_does_not_break_the_loop(tmp_path):
    bot, app = _bot(tmp_path)
    bot._issues_polled = 0

    def boom(*a, **k):
        raise RuntimeError("502")
    bot.gh.open_agent_issues = boom
    asyncio.run(bot._poll_issues(app))
    assert app.bot.sent == []
