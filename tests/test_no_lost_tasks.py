"""v48: обрыв связи, длинный отчёт и сбой ревью не теряют задачу и кнопку Merge."""
import asyncio
import json
import subprocess
import types

import pytest

from office.bot import MESSAGE_LIMIT, OfficeBot, fit_message, format_result
from office.config import Settings
from office.worker import Result, Task

TASK = Task(1, "задача", "", repo="o/r", base_branch="main")


def _bot(tmp_path, **kw):
    bot = OfficeBot(Settings(telegram_token="t", owner_id=1, github_token="x",
                             github_repo="o/r", workspace=tmp_path / "ws", **kw))
    bot.SAY_RETRIES = (0.0, 0.0)
    return bot


class Telegram:
    """Ведёт себя как настоящий: длинное сообщение отвергает целиком."""

    def __init__(self):
        self.sent, self.fail = [], 0

    async def send_message(self, _chat, text, reply_markup=None, **_kw):
        if self.fail:
            self.fail -= 1
            raise ConnectionError("нет связи")
        if len(text.encode("utf-16-le")) // 2 > 4096:
            raise ValueError("Message is too long")
        self.sent.append((text, reply_markup))


def _ready(**kw):
    return Result(**{**dict(ok=True, pr_number=5, pr_url="https://pr/5", head_sha="a" * 40,
                            tests_passed=True, tests_ran=3, checklist=True, summary="готово"),
                     **kw})


def _work(bot, tg, handle):
    bot.store.add(1, "задача", "", "o/r", "main")
    bot.store.claim()
    bot.worker.handle = handle
    asyncio.run(bot._work(types.SimpleNamespace(bot=tg), TASK, bot.worker))
    return tuple(bot.store.db.execute("SELECT status, attempts FROM tasks").fetchone())


def test_a_lost_greeting_does_not_burn_an_attempt(tmp_path):
    tg = Telegram()
    tg.fail = 1

    async def handle(_task):
        return _ready()

    assert _work(_bot(tmp_path), tg, handle) == ("done", 0)
    assert tg.sent[-1][1] is not None


def test_the_result_is_sent_again_after_a_connection_blip(tmp_path):
    tg = Telegram()

    async def handle(_task):
        tg.fail = 2
        return _ready()

    assert _work(_bot(tmp_path), tg, handle) == ("done", 0)
    assert "https://pr/5" in tg.sent[-1][0] and tg.sent[-1][1] is not None


def test_a_long_report_still_brings_the_button(tmp_path):
    tg = Telegram()

    async def handle(_task):
        return _ready(summary="слово " * 3000, warnings=["😀" * 300] * 9)

    _work(_bot(tmp_path), tg, handle)
    text, buttons = tg.sent[-1]
    assert "Задача #1 готова" in text and "https://pr/5" in text
    assert buttons is not None


@pytest.mark.parametrize("text", ["я" * 9000, "😀" * 5000, "a" + "😀" * 5000])
def test_fit_message_respects_the_telegram_limit(text):
    out = fit_message(text)
    assert len(out.encode("utf-16-le")) // 2 <= MESSAGE_LIMIT
    assert out[0] == text[0] and out[-1] == text[-1]


def test_short_messages_are_left_alone():
    text = format_result(TASK, _ready())
    assert fit_message(text) == text
    assert fit_message("я" * MESSAGE_LIMIT) == "я" * MESSAGE_LIMIT


def test_a_crashed_review_does_not_lose_the_pr(tmp_path):
    bot, tg = _bot(tmp_path, review_pr=True), Telegram()

    async def handle(_task):
        return _ready()

    async def review(_task):
        raise RuntimeError("Таймаут 1800s")

    bot.worker.review = review
    assert _work(bot, tg, handle) == ("done", 0)
    assert tg.sent[-1][1] is not None


# --- план ------------------------------------------------------------------------

def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   cwd=cwd, check=True, capture_output=True)


def _plan(bot, tmp_path, repo="o/new"):
    """План с настоящим git; вместо агента запоминаем, какой код он увидел."""
    remote = tmp_path / "remote"
    remote.mkdir()
    _git(remote, "init", "-q", "-b", "trunk")
    (remote / "whose.txt").write_text("new", encoding="utf-8")
    _git(remote, "add", ".")
    _git(remote, "commit", "-qm", "init")
    bot.store.add_project(repo, "trunk")
    worker, seen = bot.worker, []
    worker.gh = types.SimpleNamespace(clone_url=lambda token, repo=None: str(remote))
    real = worker._run

    async def run(*args, **kw):
        if args[0] == "git":
            return await real(*args, **kw)
        seen.append((worker.repo_dir / "whose.txt").read_text(encoding="utf-8"))
        return 0, json.dumps({"result": "нет задач", "total_cost_usd": 1.5})

    worker._run = run
    asyncio.run(worker.plan("просьба", repo))
    return seen


def test_plan_reads_the_project_it_was_asked_about(tmp_path):
    bot = _bot(tmp_path)
    old = bot.worker.dir_for("o/old")
    old.mkdir(parents=True)
    (old / "whose.txt").write_text("old", encoding="utf-8")
    bot.worker.repo_dir = old  # осталась от прошлой задачи
    assert _plan(bot, tmp_path) == ["new"]


def test_plan_after_a_cancelled_task_is_not_cancelled(tmp_path):
    bot = _bot(tmp_path)
    bot.worker.cancel()
    assert _plan(bot, tmp_path) == ["new"]


def test_plan_cost_reaches_the_daily_total(tmp_path):
    bot = _bot(tmp_path)
    _plan(bot, tmp_path)
    assert bot.store.spent() == 1.5


def test_review_cost_reaches_the_daily_total(tmp_path):
    bot = _bot(tmp_path)

    async def run(*args, **_kw):
        if args[0] == "git":
            return 0, "M\0a.py\0" if "--name-status" in args else "diff"
        return 0, json.dumps({"result": "[]", "total_cost_usd": 0.5})

    bot.worker._run = run
    asyncio.run(bot.worker.review(TASK))
    assert bot.store.spent() == 0.5
