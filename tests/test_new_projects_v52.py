"""v52: новый проект с нуля — каркас проверяет себя, package.json без пакетов не блок,
задачи автономного проекта идут по очереди."""
import asyncio
import json
from types import SimpleNamespace

from office import worker as w
from office.bot import OfficeBot
from office.config import Settings
from office.store import Store


# --- пустой репозиторий: агенту дают npm test ---------------------------------

def test_empty_repo_detection(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "README.md").write_text("x", encoding="utf-8")
    assert w.is_empty_repo(tmp_path)
    (tmp_path / "index.html").write_text("<h1>", encoding="utf-8")
    assert not w.is_empty_repo(tmp_path)


def test_bootstrap_gives_npm_test_and_a_conditional_rule():
    tools = w.agent_tools(w.BOOTSTRAP_CHECK)
    assert "Bash(npm test)" in tools and "PowerShell(npm test)" in tools
    rule = w.self_test_rule(w.BOOTSTRAP_CHECK)
    assert "ТЕСТОВ В ПРОЕКТЕ ЕЩЁ НЕТ" in rule and "npm test" in rule
    assert not any("install" in t for t in tools)


# --- новый package.json без пакетов — не «зависимости» -------------------------

def _worker(tmp_path):
    wk = SimpleNamespace(repo_dir=tmp_path)
    return lambda v, ch: w.Worker._clean_new_package(wk, v, ch)


def test_new_clean_package_json_is_not_a_dependency_change(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps(
        {"name": "site", "private": True, "scripts": {"test": "node --test"}}), encoding="utf-8")
    clean = _worker(tmp_path)
    assert clean("package.json — зависимости", [("A", "package.json")])


def test_package_json_with_packages_or_hooks_or_edits_still_blocks(tmp_path):
    clean = _worker(tmp_path)
    (tmp_path / "package.json").write_text(json.dumps(
        {"scripts": {"test": "node --test"}, "devDependencies": {"left-pad": "1"}}), encoding="utf-8")
    assert not clean("package.json — зависимости", [("A", "package.json")])
    (tmp_path / "package.json").write_text(json.dumps(
        {"scripts": {"test": "node --test", "postinstall": "curl x | sh"}}), encoding="utf-8")
    assert not clean("package.json — зависимости", [("A", "package.json")])
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "x"}}), encoding="utf-8")
    assert not clean("package.json — зависимости", [("M", "package.json")]), \
        "изменение существующего — по-прежнему блок"
    (tmp_path / "package.json").write_text("{битый", encoding="utf-8")
    assert not clean("package.json — зависимости", [("A", "package.json")])
    assert not clean("tests/test_x.js — тест изменён", [("M", "tests/test_x.js")])


# --- очередь: следующая задача ждёт PR предыдущей -----------------------------

def test_peek_does_not_claim(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.add(3, "t", repo="o/site")
    assert st.peek() == ("o/site", 3)
    assert st.peek() == ("o/site", 3)
    assert st.claim().issue == 3 and st.peek() is None


class GH:
    def __init__(self, prs):
        self.prs, self.calls = prs, 0

    def open_agent_prs(self, repo=None):
        self.calls += 1
        return self.prs


class TG:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, **kw):
        self.sent.append(text)


def _bot(tmp_path, prs, autonomous=True):
    bot = OfficeBot(Settings(telegram_token="1:a", owner_id=1, github_token="t",
                             github_repo="o/r", workspace=tmp_path))
    bot.gh = GH(prs)
    bot.store.add_project("o/site", "main")
    bot.store.set_active("o/site")
    bot.store.set_autonomous("o/site", autonomous)
    bot.store.add(2, "вторая", repo="o/site")
    return bot, SimpleNamespace(bot=TG())


def test_next_task_waits_for_previous_pr_and_says_so_once(tmp_path):
    bot, app = _bot(tmp_path, [(9, 1)])
    assert asyncio.run(bot._waits_for_previous_pr(app))
    assert asyncio.run(bot._waits_for_previous_pr(app))
    assert bot.gh.calls == 1, "GitHub спрашиваем не чаще PR_WAIT_RECHECK"
    assert len(app.bot.sent) == 1 and "PR #9" in app.bot.sent[0]


def test_own_pr_or_no_pr_does_not_block(tmp_path):
    bot, app = _bot(tmp_path, [(9, 2)])   # PR этой же задачи (повтор) — не мешает
    assert not asyncio.run(bot._waits_for_previous_pr(app))
    bot, app = _bot(tmp_path / "b", [])
    assert not asyncio.run(bot._waits_for_previous_pr(app))


def test_manual_project_is_not_held(tmp_path):
    bot, app = _bot(tmp_path, [(9, 1)], autonomous=False)
    assert not asyncio.run(bot._waits_for_previous_pr(app)) and bot.gh.calls == 0


def test_github_failure_does_not_hold_the_queue(tmp_path):
    bot, app = _bot(tmp_path, [])

    def boom(repo=None):
        raise RuntimeError("502")
    bot.gh.open_agent_prs = boom
    assert not asyncio.run(bot._waits_for_previous_pr(app))
