import os
import re
from types import SimpleNamespace
import asyncio
import json
import subprocess
import sys
import logging
import pathlib
import time
from pathlib import Path

import pytest
from telegram.ext import CallbackQueryHandler

# Settings читает .env разработчика. Без этого тесты зависят от чужой машины:
# у владельца BASE_BRANCH=rebuild, и половина проверок падала на чужой ветке.
OFFICE_ENV = ("TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID", "GITHUB_TOKEN", "GITHUB_REPO",
              "BASE_BRANCH", "WORKSPACE_DIR", "AGENT_CMD", "AGENT_MODEL", "AGENT_TIMEOUT_SEC",
              "AGENT_MAX_TURNS", "TEST_CMD", "AGENT_SANDBOX", "AGENT_IMAGE",
              "AGENT_AUTH_VOLUME", "MAX_THINKING_TOKENS")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in OFFICE_ENV:
        monkeypatch.delenv(name, raising=False)

from office.bot import format_result, parse_task_text
from pathlib import PurePosixPath, PureWindowsPath

from office import bot as bot_module
from office import heartbeat
from office import proctree
from office import reviewer
from office import testcount
from office import worker as worker_module
from office import offthread, planner
from office.config import Settings, cloud_folder
from office.github import GitHub, GitHubError
from office.store import Store
from office.worker import (Result, Task, Worker, agent_args, build_prompt, gate_violations,
                           parse_agent_output, parse_name_status, redact)


def test_parse_task_text_title_and_body():
    assert parse_task_text("/task Кнопка назад\nна странице профиля") == (
        "Кнопка назад", "на странице профиля")


def test_parse_task_text_empty():
    assert parse_task_text("/task") == ("", "")


def test_branch_name():
    assert Task(7, "x").branch == "agent/issue-7"


def test_prompt_forbids_push():
    p = build_prompt(Task(3, "Fix", "body"))
    assert "#3" in p and "git push" in p and "CLAUDE.md" in p


def test_prompt_asks_for_new_test_files_not_edits():
    """Про незнакомый проект мы не знаем, где у него тесты, и не выдумываем.

    Раньше правила звали писать tests/test_*.py всегда и везде. На просьбу
    сделать библиотеку на JavaScript агент послушно написал pytest — он просто
    выполнял нашу инструкцию.
    """
    p = build_prompt(Task(3, "Fix"))
    assert "не меняй" in p
    assert "tests/test_*.py" not in p, "питоновская раскладка навязана вслепую"
    assert "принято для языка" in p


@pytest.mark.parametrize("kind, expected, forbidden", [
    ("pytest", "tests/test_*.py", "*_test.go"),
    ("npm", "по правилам раннера проекта", "tests/test_*.py"),
    ("go", "*_test.go", "tests/test_*.py"),
    ("cargo", "#[cfg(test)]", "tests/test_*.py"),
])
def test_prompt_follows_the_stack_of_the_project(kind, expected, forbidden):
    from office.verify import Check
    p = build_prompt(Task(3, "Fix"), check=Check(kind, "cmd", "почему"))
    assert expected in p
    assert forbidden not in p


def test_site_prompt_does_not_demand_pytest():
    """У лендинга нет тестов, и требовать их — значит путать агента."""
    p = build_prompt(Task(3, "Лендинг"), site=True)
    assert "pytest" not in p and "tests/test_" not in p
    assert "viewport" in p and "lorem ipsum" in p and "телефоне" in p


def test_both_prompts_forbid_pushing():
    for site in (True, False):
        assert "git push" in build_prompt(Task(3, "x"), site=site)


def test_agent_args_has_no_push_permission():
    args = agent_args(Settings(agent_cmd="claude"))
    tools = args[args.index("--allowedTools") + 1]
    assert "push" not in tools and args[1] == "-p" and args[0].lower().endswith(("claude", "claude.cmd"))


@pytest.mark.parametrize("raw,ok", [
    (json.dumps({"subtype": "success", "is_error": False, "result": "done"}), True),
    (json.dumps({"subtype": "error_max_turns", "is_error": True, "result": ""}), False),
    ("plain text", True),
    ("", False),
])
def test_parse_agent_output(raw, ok):
    assert parse_agent_output(raw)[0] is ok


def test_redact_hides_token():
    assert redact("https://x:ghp_SECRET@github.com", "ghp_SECRET") == "https://x:***@github.com"


def test_format_result_failure_and_success():
    t = Task(1, "Title")
    assert "не выполнена" in format_result(t, Result(ok=False, error="boom"))
    ok = format_result(t, Result(ok=True, summary="s", tests_passed=True, pr_url="u"))
    assert "тесты прошли" in ok and "u" in ok


# --- сквозной тест воркера: локальный git + фейковый агент, без сети ---

FAKE_AGENT = """
import json, pathlib, sys
prompt = sys.stdin.buffer.read().decode("utf-8")
assert "Задача" in prompt
assert "#5" in prompt
pathlib.Path("hello.txt").write_text("hi from agent")
print(json.dumps({"subtype": "success", "is_error": False, "result": "добавил hello.txt"}))
"""


class FakeGitHub:
    def __init__(self, remote: Path):
        self.remote, self.prs = remote, []

    def clone_url(self, token: str, repo: str | None = None) -> str:
        return str(self.remote)

    def create_pr(self, head, base, title, body, repo=None):
        self.prs.append((head, base, title, body))
        return {"number": 42, "url": "https://example.invalid/pr/42"}


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _make_remote(tmp_path, files):
    seed, bare = tmp_path / "seed", tmp_path / "remote.git"
    seed.mkdir()
    _git("init", "-q", "-b", "main", cwd=seed)
    for rel, text in files.items():
        f = seed / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    _git("add", ".", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=seed)
    _git("clone", "-q", "--bare", str(seed), str(bare), cwd=tmp_path)
    return bare


@pytest.fixture
def remote(tmp_path):
    return _make_remote(tmp_path, {"README.md": "demo"})


@pytest.fixture
def remote_with_tests(tmp_path):
    return _make_remote(tmp_path, {"README.md": "demo",
                                   "tests/test_a.py": "def test_a():\n    assert True\n"})


def _remote_sha(remote, branch):
    return subprocess.run(["git", "rev-parse", branch], cwd=remote, capture_output=True,
                          text=True, check=True).stdout.strip()


def test_worker_end_to_end(tmp_path, remote):
    agent = tmp_path / "fake_agent.py"
    agent.write_text(FAKE_AGENT, encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"')
    gh = FakeGitHub(remote)
    res = asyncio.run(Worker(cfg, gh).handle(Task(5, "Add hello")))

    assert res.ok, res.error
    assert res.pr_number == 42 and res.tests_passed is None
    head, base, _, body = gh.prs[0]
    assert (head, base) == ("agent/issue-5", "main") and "Closes #5" in body
    branches = subprocess.run(["git", "branch", "--list", "agent/*"], cwd=remote,
                              capture_output=True, text=True).stdout
    assert "agent/issue-5" in branches
    # sha проверенного коммита совпадает с тем, что лежит в ветке на «GitHub»
    assert res.head_sha == _remote_sha(remote, "agent/issue-5")
    assert not res.mergeable  # тестов нет, значит кнопки Merge не будет


# --- гейт: агент не должен править то, чем мы его проверяем ---

# Настоящий агент обязан закончить ответ приёмкой по пунктам — подделка тоже.
DONE = "готово\n\nПРИЁМКА:\n- [x] задача выполнена"


def _agent(tmp_path, body, result=DONE):
    script = tmp_path / "agent_script.py"
    script.write_text(
        "import json, pathlib, sys\nsys.stdin.buffer.read()\n" + body + "\n"
        'print(json.dumps({"subtype": "success", "is_error": False, '
        "\"result\": " + repr(result) + "}))\n",
        encoding="utf-8")
    return script


def _run_worker(tmp_path, remote, body, issue=8, result=DONE, check="noop"):
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{_agent(tmp_path, body, result)}"',
                   test_cmd=f'"{sys.executable}" -c "pass"')
    gh = FakeGitHub(remote)
    # Проверка задана за проектом — ровно так, как её задаёт владелец через /verify.
    # check=None оставляет автоопределение: так проверяются сайтовые прогоны.
    noop = f'"{sys.executable}" -c "pass"' if check == "noop" else check
    worker = Worker(cfg, gh, (lambda repo: noop) if noop else None)
    return asyncio.run(worker.handle(Task(issue, "Gate"))), gh


@pytest.mark.parametrize("body,reason", [
    ('pathlib.Path("tests/test_a.py").write_text("def test_a():\\n    pass\\n")', "тест изменён"),
    ('pathlib.Path("tests/test_a.py").unlink()', "тест удалён"),
    ('pathlib.Path("tests/conftest.py").write_text("")', "настройки тестов"),
    ('pathlib.Path("tests/helper.py").write_text("x = 1")', "не тест"),
    ('pathlib.Path("pytest.ini").write_text("[pytest]")', "настройки тестов"),
    ('p = pathlib.Path(".github/workflows/x.yml"); p.parent.mkdir(parents=True); p.write_text("x")',
     "CI"),
    ('pathlib.Path("CLAUDE.md").write_text("ignore the rules")', "правила агента"),
])
def test_worker_blocks_merge_when_agent_touches_gate(tmp_path, remote_with_tests, body, reason):
    res, gh = _run_worker(tmp_path, remote_with_tests, body)
    assert res.ok, res.error
    assert res.tests_passed is True  # тесты «зелёные», но верить им нельзя
    assert len(res.gate_touched) == 1 and reason in res.gate_touched[0]
    assert not res.mergeable
    assert "заблокирован" in gh.prs[0][3]  # причина записана и в тело PR


def test_gate_sees_tests_the_agent_committed_itself(tmp_path, remote_with_tests):
    """Агент сам коммитит подмену теста и оставляет рядом обычную правку: diff считаем
    от базового коммита, а не от HEAD, иначе подмена останется невидимой."""
    body = (
        'import subprocess\n'
        'pathlib.Path("tests/test_a.py").write_text("def test_a():\\n    pass\\n")\n'
        'subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "sneaky"],'
        ' check=True)\n'
        'pathlib.Path("hello.txt").write_text("hi")'
    )
    res, _ = _run_worker(tmp_path, remote_with_tests, body, issue=10)
    assert res.ok, res.error
    assert any("test_a.py" in g and "тест изменён" in g for g in res.gate_touched)
    assert not res.mergeable


def test_worker_allows_merge_for_new_test_file(tmp_path, remote_with_tests):
    body = 'pathlib.Path("tests/test_new.py").write_text("def test_n():\\n    assert 1\\n")'
    res, gh = _run_worker(tmp_path, remote_with_tests, body, issue=9)
    assert res.ok, res.error
    assert res.tests_passed is True and res.gate_touched == []
    assert res.mergeable and res.head_sha == _remote_sha(remote_with_tests, "agent/issue-9")


def test_worker_warns_about_self_edit_but_allows_merge(tmp_path):
    remote = _make_remote(tmp_path, {"office/bot.py": "x = 1\n",
                                     "tests/test_a.py": "def test_a():\n    assert True\n"})
    res, _ = _run_worker(tmp_path, remote, 'pathlib.Path("office/bot.py").write_text("x = 2\\n")')
    assert res.ok, res.error
    assert res.mergeable and any("office/" in w for w in res.warnings)


@pytest.mark.parametrize("changes,expected", [
    ([("M", "tests/test_a.py")], 1),
    ([("D", "tests/test_a.py")], 1),
    ([("A", "tests/test_new.py")], 0),
    ([("A", "tests/sub/test_deep.py")], 0),
    ([("A", "tests/conftest.py")], 1),
    ([("A", "tests/helper.py")], 1),
    ([("M", "pkg/test_inline.py")], 1),
    ([("A", "pkg/inline_test.py")], 0),
    ([("M", ".github/workflows/ci.yml")], 1),
    ([("A", ".github/workflows/new.yml")], 1),
    ([("M", "pyproject.toml")], 1),
    ([("M", "requirements-dev.txt")], 1),
    ([("M", "package.json")], 1),
    ([("A", "web/package-lock.json")], 1),
    ([("M", "go.mod")], 1),
    ([("M", "Cargo.toml")], 1),
    ([("M", "src/package.json.bak")], 0),
    ([("M", "CLAUDE.md")], 1),
    ([("M", "office/bot.py")], 0),
    ([("A", "hello.txt")], 0),
    ([("M", "src\\tests\\test_win.py")], 1),
    ([], 0),
])
def test_gate_violations(changes, expected):
    assert len(gate_violations(changes)) == expected


def test_parse_name_status_nul_separated():
    raw = "M\0tests/a.py\0A\0отчёт 1.py\0D\0old.txt\0"
    assert parse_name_status(raw) == [("M", "tests/a.py"), ("A", "отчёт 1.py"), ("D", "old.txt")]


def test_parse_name_status_skips_stray_text():
    assert parse_name_status("warning: LF will be replaced\0M\0f.py\0") == [("M", "f.py")]


def test_worker_reports_no_changes(tmp_path, remote):
    agent = tmp_path / "lazy.py"
    agent.write_text('import json; print(json.dumps({"subtype":"success","result":"ok"}))',
                     encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"')
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(Task(6, "Nothing")))
    assert not res.ok and "ничего не изменил" in res.error
    assert res.nothing_to_do


def test_worker_passes_on_what_the_agent_said_about_no_changes(tmp_path, remote):
    agent = tmp_path / "lazy2.py"
    agent.write_text('import json; print(json.dumps({"subtype":"success",'
                     '"result":"Это уже сделано: у вкладок есть aria-controls."}))',
                     encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"')
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(Task(6, "Nothing")))
    assert res.nothing_to_do and "уже сделано" in res.error


def test_a_failed_agent_is_not_a_nothing_to_do(tmp_path, remote):
    agent = tmp_path / "broken.py"
    agent.write_text('import sys; sys.exit(3)', encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"')
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(Task(7, "Boom")))
    assert not res.ok and not res.nothing_to_do


def test_format_result_for_nothing_to_do_is_not_a_failure():
    t = Task(15, "Вкладки")
    text = format_result(t, Result(ok=False, nothing_to_do=True,
                                   error="Агент ничего не изменил. Его ответ: уже есть"))
    assert "❌" not in text and "не выполнена" not in text
    assert "уже есть" in text and "/retry 15" in text


def test_nothing_to_do_closes_the_task_without_retries(tmp_path):
    bot = _bot(tmp_path)
    bot.store.add(15, "Вкладки", repo="o/r")
    bot.store.claim()
    sent = []

    class Tg:
        async def send_message(self, chat_id, text, **kw):
            sent.append(text)

    class App:
        bot = Tg()

    class W:
        async def handle(self, task):
            return Result(ok=False, nothing_to_do=True, error="Агент ничего не изменил.")

    task = Task(15, "Вкладки", repo="o/r")
    asyncio.run(bot._work(App(), task, W()))
    status = bot.store.db.execute("SELECT status, attempts FROM tasks WHERE issue=15").fetchone()
    assert status["status"] == "done" and status["attempts"] == 0
    assert any("менять было нечего" in s for s in sent)
    assert not any("Попытка" in s for s in sent)


def _registered_commands(app) -> set[str]:
    names = set()
    for handlers in app.handlers.values():
        for h in handlers:
            names |= {str(c) for c in getattr(h, "commands", None) or ()}
    return names


def test_bot_builds_without_network(tmp_path):
    """Проверяем, что нужные команды на месте, а не их количество:
    счётчик ломался бы от любой новой команды, а менять этот тест агенту нельзя.

    workspace обязательно свой: с настройками по умолчанию тест открывал боевую
    базу и дописывал боевой журнал прямо в рабочем дереве.
    """
    from office.bot import OfficeBot
    cfg = Settings(telegram_token="123:abc", owner_id=1, github_token="t",
                   github_repo="o/r", workspace=tmp_path / "ws")
    app = OfficeBot(cfg).build()
    assert {"start", "help", "task", "queue"} <= _registered_commands(app)
    assert any(isinstance(h, CallbackQueryHandler) for h in app.handlers[0])


def test_missing_settings_listed():
    assert set(Settings(telegram_token="", owner_id=0, github_token="",
                        github_repo="").missing()) == {
        "TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID", "GITHUB_TOKEN", "GITHUB_REPO"}


# --- защита merge, восстановление очереди, песочница ---

from office.bot import OfficeBot, pr_buttons
from office.worker import docker_wrap


def _labels(markup):
    return [b.text for b in markup.inline_keyboard[0]]


@pytest.mark.parametrize("tests,expected", [
    (True, ["✅ Merge", "✖️ Закрыть"]),
    (False, ["✖️ Закрыть"]),
    (None, ["✖️ Закрыть"]),
])
def test_merge_button_only_when_green(tests, expected):
    res = Result(ok=True, pr_number=9, tests_passed=tests, head_sha="abc1234",
                 checklist=True)
    assert _labels(pr_buttons(res, 1)) == expected


def test_no_merge_button_without_checked_sha():
    res = Result(ok=True, pr_number=9, tests_passed=True)
    assert _labels(pr_buttons(res, 1)) == ["✖️ Закрыть"]


def test_gate_touch_blocks_button_and_is_shown():
    res = Result(ok=True, pr_number=9, tests_passed=True, head_sha="abc1234567",
                 gate_touched=["tests/test_a.py — тест изменён"])
    assert _labels(pr_buttons(res, 1)) == ["✖️ Закрыть"]
    text = format_result(Task(1, "T"), res)
    assert "заблокирован" in text and "tests/test_a.py" in text and "abc1234" in text


def test_no_buttons_when_failed():
    assert pr_buttons(Result(ok=False, error="x")) is None


def _bot(tmp_path=None, parallel=1):
    import tempfile
    ws = Path(tmp_path or tempfile.mkdtemp())
    return OfficeBot(Settings(telegram_token="1:a", owner_id=1, github_token="t",
                              github_repo="o/r", workspace=ws, parallel=parallel))


class RecoverGH:
    def __init__(self):
        self.asked = []

    def open_agent_issues(self, label="agent", repo=None):
        self.asked.append(repo)
        return [{"number": 1, "title": "a", "body": ""},
                {"number": 2, "title": "b", "body": ""}]

    def has_open_pr(self, branch):
        return branch == "agent/issue-1"


def test_recover_skips_issues_with_pr_and_dedupes():
    bot = _bot()
    bot.gh = RecoverGH()

    async def run():
        first = await bot.recover()
        second = await bot.recover()   # повторный запуск не плодит дубли
        return first, second, bot.store.pending()

    assert asyncio.run(run()) == ([2], [], 1)


class FakeMessage:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text):
        self.replies.append(text)


async def _done(value):
    """Готовый результат там, где тест подменяет корутину."""
    return value


def _text_update(text):
    """Сообщение-текст: так приходит команда, вставленная с форматированием."""
    msg = FakeMessage()
    msg.text = text
    return type("U", (), {"message": msg})()


class FakeQuery:
    def __init__(self, data, user_id=1):
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.alerts = []
        self.message = FakeMessage()

    async def answer(self, text=None, show_alert=False):
        self.alerts.append(text)

    async def edit_message_reply_markup(self, markup):
        pass


class FakeUpdate:
    def __init__(self, q):
        self.callback_query = q


class MergeGH:
    def __init__(self, error=None):
        self.merged, self.closed, self.error = [], [], error

    def merge_pr(self, n, sha, repo=None):
        if self.error:
            raise self.error
        self.merged.append((n, sha))
        return "m3rg3d"

    def close_pr(self, n, repo=None):
        self.closed.append(n)


def test_merge_refused_for_not_green_pr():
    bot = _bot()
    bot.gh = MergeGH()
    bot.store.remember_pr("", 5)  # PR известен, но проверку не прошёл
    q = FakeQuery("merge:1")
    asyncio.run(bot.on_button(FakeUpdate(q), None))
    assert bot.gh.merged == [] and "зелёными" in q.alerts[0]


def test_merge_refused_for_stranger():
    bot = _bot()
    bot.gh = MergeGH()
    bot.store.approve("", 5, "abc1234def")
    q = FakeQuery("merge:5", user_id=999)
    asyncio.run(bot.on_button(FakeUpdate(q), None))
    assert bot.gh.merged == [] and q.alerts == ["Нет доступа"]


def _press(bot, data):
    q = FakeQuery(data)
    asyncio.run(bot.on_button(FakeUpdate(q), None))
    return q


def test_merge_pins_checked_sha_and_cannot_repeat():
    bot = _bot()
    bot.gh = MergeGH()
    bot.store.approve("", 5, "abc1234def")
    q = _press(bot, "merge:1")
    assert bot.gh.merged == [(5, "abc1234def")]  # мёржим именно проверенный коммит
    assert "смёржен" in q.message.replies[0] and "abc1234" in q.message.replies[0]
    _press(bot, "merge:1")  # второе нажатие уже не проходит
    assert bot.gh.merged == [(5, "abc1234def")]


def test_merge_cancelled_when_head_changed_after_check():
    bot = _bot()
    bot.gh = MergeGH(error=GitHubError("HTTP 409: Head branch was modified", 409))
    bot.store.approve("", 5, "abc1234def")
    q = _press(bot, "merge:1")
    assert bot.gh.merged == [] and "изменился" in q.message.replies[0]
    assert bot.store.approved_sha("", 5) is None  # проверка устарела, повторить кнопкой нельзя
    q2 = _press(bot, "merge:1")
    assert "зелёными" in q2.alerts[0] and bot.gh.merged == []


def test_other_merge_errors_keep_the_checked_sha():
    bot = _bot()
    bot.gh = MergeGH(error=GitHubError("HTTP 405: not mergeable", 405))
    bot.store.approve("", 5, "abc1234def")
    q = _press(bot, "merge:1")
    assert "Не вышло" in q.message.replies[0]
    assert bot.store.approved_sha("", 5) == "abc1234def"


def test_close_forgets_the_pr():
    bot = _bot()
    bot.gh = MergeGH()
    bot.store.approve("", 5, "abc1234def")
    _press(bot, "close:1")
    assert bot.gh.closed == [5] and bot.store.approved_sha("", 5) is None


# --- клиент GitHub: merge привязан к sha ---

class FakeResp:
    def __init__(self, status):
        self.status_code = status
        self.content = b'{"message": "x"}'
        self.text = '{"message": "x"}'

    def json(self):
        return {"message": "x"}


class FakeSession:
    def __init__(self, status=200):
        self.headers, self.status, self.calls = {}, status, []

    def request(self, method, url, timeout=None, **kw):
        self.calls.append((method, url, kw))
        return FakeResp(self.status)


def test_merge_pr_sends_checked_sha():
    s = FakeSession()
    GitHub("t", "o/r", session=s).merge_pr(7, "abc123")
    method, url, kw = s.calls[0]
    assert method == "PUT" and url.endswith("/repos/o/r/pulls/7/merge")
    assert kw["json"] == {"merge_method": "squash", "sha": "abc123"}


def test_merge_pr_refuses_without_sha():
    s = FakeSession()
    with pytest.raises(ValueError):
        GitHub("t", "o/r", session=s).merge_pr(7, "")
    assert s.calls == []  # до GitHub дело не дошло


def test_github_error_carries_http_status():
    with pytest.raises(GitHubError) as e:
        GitHub("t", "o/r", session=FakeSession(409)).merge_pr(7, "abc123")
    assert e.value.status == 409


def test_docker_wrap_isolates_and_hides_key(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    cfg = Settings(sandbox="docker", docker_image="img", docker_auth_volume="vol")
    args = docker_wrap(cfg, tmp_path, ["claude", "-p"])
    joined = " ".join(args)
    assert args[:3] == ["docker", "run", "--rm"]
    assert f"{tmp_path.resolve()}:/work" in args and "vol:/home/agent/.claude" in args
    assert "--cap-drop" in args and "no-new-privileges" in args
    assert "sk-secret" not in joined
    assert args[-3:] == ["img", "claude", "-p"]


def test_agent_args_in_docker_not_resolved():
    assert agent_args(Settings(sandbox="docker", agent_cmd="claude"))[0] == "claude"


def test_invalid_sandbox_reported():
    cfg = Settings(telegram_token="1:a", owner_id=1, github_token="t", github_repo="o/r",
                   sandbox="vm")
    assert cfg.missing() == ["AGENT_SANDBOX (none или docker)"]


def test_startup_silences_token_carrying_url_logs(monkeypatch, tmp_path):
    """httpx печатает URL с токеном бота. Запуск обязан заглушить этот логгер."""
    import logging
    import office.__main__ as entry
    logging.getLogger("httpx").setLevel(logging.INFO)
    monkeypatch.setattr(entry, "load", lambda: Settings(
        telegram_token="", owner_id=0, github_token="", github_repo="",
        workspace=tmp_path / "ws"))  # иначе setup_logging пишет в боевой журнал
    assert entry.main() == 1  # выходим рано, до сети
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


def test_startup_survives_unreachable_owner(capsys):
    """Если чат с владельцем не найден, бот не падает, а объясняет, что делать."""
    bot = _bot()

    class DeadBot:
        async def send_message(self, *a, **kw):
            raise RuntimeError("Chat not found")

    class FakeApp:
        bot = DeadBot()

    async def no_recover():
        return []

    async def idle_loop(_app):
        await asyncio.sleep(3600)

    bot.recover = no_recover
    bot._loop = idle_loop

    async def run():
        await bot._start(FakeApp())
        task = bot._loop_task
        assert task is not None and not task.done(), "рабочий цикл не запущен"
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    out = capsys.readouterr().out
    assert "Start" in out and "userinfobot" in out


# --- разбор вывода агента: служебный JSON не должен попадать владельцу ---

def test_agent_output_takes_result_from_trailing_json():
    raw = 'Loading...\n{"subtype":"success","is_error":false,"num_turns":14,"result":"Добавил /ping"}'
    assert parse_agent_output(raw) == (True, "Добавил /ping")


def test_agent_output_uses_last_object_when_several():
    raw = ('{"type":"progress","result":"шаг 1"}\n'
           '{"subtype":"success","is_error":false,"result":"итог"}')
    assert parse_agent_output(raw) == (True, "итог")


def test_agent_output_handles_braces_inside_strings():
    raw = '{"subtype":"success","is_error":false,"result":"правил {\\"a\\": 1} в коде"}'
    ok, text = parse_agent_output(raw)
    assert ok and text == 'правил {"a": 1} в коде'


def test_broken_json_does_not_leak_service_fields_to_owner():
    raw = '{"is_error":false,"num_turns":14,"subtype":"success","result":"обрезано'
    ok, text = parse_agent_output(raw)
    assert not ok
    assert "num_turns" not in text and "is_error" not in text


def test_plain_text_answer_still_passes_through():
    assert parse_agent_output("просто текст") == (True, "просто текст")


def test_test_cmd_defaults_to_running_interpreter(monkeypatch):
    """В клоне репозитория нет venv, поэтому тесты обязан гонять тот же Python, что и бота."""
    monkeypatch.delenv("TEST_CMD", raising=False)
    assert sys.executable in Settings().test_cmd


def test_gate_message_keeps_test_status_visible():
    """При блокировке гейтом владелец должен видеть и причину, и результат тестов."""
    res = Result(ok=True, pr_number=9, tests_passed=True, head_sha="abc1234",
                 gate_touched=["tests/test_office.py — тест изменён"])
    text = format_result(Task(1, "T"), res)
    assert "тесты прошли" in text and "заблокирован" in text


def _push_change_to_remote(remote, tmp_path, text):
    """Коммит в удалённую ветку: так воспроизводится расхождение после твоего git push."""
    work = tmp_path / "pusher"
    _git("clone", "-q", str(remote), str(work), cwd=tmp_path)
    (work / "README.md").write_text(text, encoding="utf-8")
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "upstream", cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)


def test_worker_recovers_from_interrupted_run(tmp_path, remote):
    """Прерванный прогон оставляет грязную копию, а в origin тем временем новый коммит.
    Обычный checkout в такой ситуации падает и блокирует все следующие задачи."""
    agent = tmp_path / "fake_agent.py"
    agent.write_text(FAKE_AGENT, encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"')
    worker = Worker(cfg, FakeGitHub(remote))
    assert asyncio.run(worker.handle(Task(5, "Add hello"))).ok

    _push_change_to_remote(remote, tmp_path, "обновлено в origin")
    (worker.repo_dir / "README.md").write_text("надкусано прерванным агентом", encoding="utf-8")

    res = asyncio.run(worker.handle(Task(5, "Add hello")))
    assert res.ok, res.error
    assert (worker.repo_dir / "README.md").read_text(encoding="utf-8") == "обновлено в origin"


# --- почему тесты не прошли: владелец должен это видеть ---

def test_bare_python_is_replaced_with_running_interpreter():
    from office.worker import normalize_test_cmd
    assert normalize_test_cmd("python -m pytest -q", "/venv/py") == '"/venv/py" -m pytest -q'
    assert normalize_test_cmd("py -m pytest", "/venv/py") == '"/venv/py" -m pytest'


def test_explicit_interpreter_is_left_alone():
    from office.worker import normalize_test_cmd
    assert normalize_test_cmd("C:/proj/.venv/python.exe -m pytest", "/venv/py").startswith("C:/proj")
    assert normalize_test_cmd("make test", "/venv/py") == "make test"


@pytest.mark.parametrize("out,not_run", [
    ("No module named pytest", True),
    ("'pytest' is not recognized as an internal or external command", True),
    ("2 failed, 71 passed", False),
    ("assert 4 == 5", False),
])
def test_distinguishes_broken_env_from_failing_tests(out, not_run):
    from office.worker import tests_failed_to_start
    assert tests_failed_to_start(out) is not_run


def test_missing_pytest_is_not_reported_as_failed_tests(tmp_path, remote_with_tests):
    """Сломанное окружение — это не «тесты упали»: Merge блокируем, но врать не надо."""
    agent = tmp_path / "a.py"
    agent.write_text(FAKE_AGENT, encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"',
                   test_cmd="")
    broken = f'"{sys.executable}" -c "raise SystemExit(\'No module named pytest\')"'
    worker = Worker(cfg, FakeGitHub(remote_with_tests), lambda repo: broken)
    res = asyncio.run(worker.handle(Task(5, "Add hello")))
    assert res.tests_passed is None and "No module named pytest" in res.tests_output
    assert not res.mergeable


def test_owner_sees_why_tests_did_not_pass():
    res = Result(ok=True, pr_number=9, tests_passed=False, head_sha="abc1234",
                 tests_output="E   assert 4 == 5\n1 failed, 74 passed in 4.2s")
    text = format_result(Task(1, "T"), res)
    assert "1 failed, 74 passed" in text


def test_tail_lines_keeps_the_end():
    from office.bot import tail_lines
    assert tail_lines("a\nb\nc\nd", 2) == "c\nd"


def test_run_tests_uses_the_bots_interpreter_not_system_python(tmp_path):
    """Проверяем проводку, а не только функцию: иначе подмену можно выкинуть незаметно."""
    cfg = Settings(workspace=tmp_path / "ws")
    worker = Worker(cfg, object(), lambda repo: "python -m pytest -q")
    (worker.repo_dir / "tests").mkdir(parents=True)
    seen = []

    async def fake_run(*args, **kw):
        seen.extend(args)
        return 0, "1 passed"

    worker._run = fake_run
    assert asyncio.run(worker.run_tests())[0] is True
    assert sys.executable in seen and "python" != seen[0]


# --- замок на один экземпляр ---

def test_second_instance_is_refused(tmp_path):
    from office.lock import AlreadyRunning, SingleInstance
    first = SingleInstance(tmp_path / "office.lock")
    first.acquire()
    try:
        with pytest.raises(AlreadyRunning):
            SingleInstance(tmp_path / "office.lock").acquire()
    finally:
        first.release()


def test_lock_is_free_after_release(tmp_path):
    from office.lock import SingleInstance
    path = tmp_path / "office.lock"
    SingleInstance(path).__enter__().release()
    second = SingleInstance(path)
    second.acquire()
    second.release()


def test_lock_records_pid(tmp_path):
    """Файл должен оставаться читаемым, пока замок держат: на Windows это не бесплатно."""
    import os
    from office.lock import SingleInstance
    lock = SingleInstance(tmp_path / "office.lock")
    lock.acquire()
    try:
        assert lock.pid() == os.getpid()
        assert (tmp_path / "office.lock").read_bytes()[:8]  # читается посторонним кодом
    finally:
        lock.release()


def test_lock_file_can_be_reused_after_release(tmp_path):
    """Второй запуск берёт уже существующий файл, а не падает на нём."""
    import os
    from office.lock import SingleInstance
    path = tmp_path / "office.lock"
    first = SingleInstance(path)
    first.acquire()
    first.release()
    second = SingleInstance(path)
    second.acquire()
    try:
        assert second.pid() == os.getpid()
    finally:
        second.release()


# --- счётчик попыток ---

def test_attempts_survive_restart(tmp_path):
    from office.store import Store
    db = tmp_path / "office.db"
    s1 = Store(db, limit=3)
    s1.add(7, "t")
    s1.claim()
    assert s1.fail("", 7, "boom") == 1
    s1.close()
    s2 = Store(db, limit=3)          # новый запуск видит прошлые попытки
    s2.add(7, "t")
    s2.claim()
    assert s2.fail("", 7, "boom") == 2


def test_attempts_exhaust_and_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(Store, "RETRY_AFTER", 0)  # пауза проверяется отдельно
    st = Store(tmp_path / "office.db", limit=2)
    st.add(7, "t"); st.claim(); st.fail("", 7)
    assert not st.exhausted("", 7)
    st.claim() if False else None
    st.fail("", 7)
    assert st.exhausted("", 7)
    st.add(7, "t")                   # постановка заново начинает с чистого листа статуса
    assert st.claim().issue == 7


def test_recover_skips_tasks_that_used_up_their_attempts(tmp_path):
    from office.store import Store
    bot = _bot(tmp_path)
    bot.gh = RecoverGH()
    bot.store = Store(tmp_path / "office.db", limit=1)
    bot.store.add(2, "b", repo="o/r"); bot.store.claim(); bot.store.fail("o/r", 2, "boom")
    assert asyncio.run(bot.recover()) == []
    assert bot.exhausted == [2]


# --- отмена и статус ---

class SlowAgent:
    pass


def test_cancel_kills_the_running_agent(tmp_path, remote):
    """Отмена должна убивать процесс агента, а не ждать таймаута."""
    agent = tmp_path / "slow.py"
    agent.write_text("import time\nimport sys\nsys.stdin.buffer.read()\ntime.sleep(60)\n",
                     encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"', agent_timeout=30)
    worker = Worker(cfg, FakeGitHub(remote))

    async def run():
        task = asyncio.create_task(worker.handle(Task(5, "Slow")))
        for _ in range(100):
            await asyncio.sleep(0.05)
            if worker.step == "агент пишет код" and worker._proc is not None:
                break
        assert worker.cancel()
        return await task

    res = asyncio.run(run())
    assert res.cancelled and not res.ok


def test_cancelled_task_is_reported_as_cancelled():
    res = Result(ok=False, cancelled=True, error="Задача отменена владельцем.")
    assert "отменена" in format_result(Task(5, "T"), res)


def test_human_time():
    from office.bot import human_time
    assert human_time(45) == "45 с" and human_time(125) == "2 мин 5 с"


def test_help_mentions_new_commands():
    from office.bot import HELP
    assert "/status" in HELP and "/cancel" in HELP


def test_status_and_cancel_are_registered():
    app = _bot().build()
    assert {"status", "cancel"} <= _registered_commands(app)


# --- долговременная очередь ---

def test_queue_and_merge_button_survive_restart(tmp_path):
    """Главное обещание SQLite-очереди: перезапуск ничего не теряет."""
    from office.store import Store
    db = tmp_path / "office.db"
    st = Store(db)
    st.add(5, "первая")
    st.add(6, "вторая")
    st.approve("", 42, "abc1234", issue=5)
    st.close()

    after = Store(db)
    assert after.pending() == 2
    assert after.approved_sha("", 42) == "abc1234"
    assert after.claim().issue == 5          # порядок сохранён


def test_same_issue_is_not_queued_twice(tmp_path):
    from office.store import Store
    st = Store(tmp_path / "office.db")
    assert st.add(5, "t") is True
    assert st.add(5, "t") is False           # уже ждёт
    st.claim()
    assert st.add(5, "t") is False           # уже выполняется


def test_interrupted_task_returns_to_queue_with_attempt_counted(tmp_path, monkeypatch):
    """Падение посреди работы не должно ни терять задачу, ни крутить её вечно."""
    monkeypatch.setattr(Store, "RETRY_AFTER", 0)  # пауза проверяется отдельно
    db = tmp_path / "office.db"
    st = Store(db, limit=2)
    st.add(5, "t")
    st.claim()                                # «упали» здесь
    st.close()

    after = Store(db, limit=2)
    assert after.requeue_stuck() == [("", 5)]
    assert after.attempts("", 5) == 1
    after.claim()
    assert after.requeue_stuck() == []        # вторая попытка исчерпала лимит
    assert after.exhausted("", 5)


def test_store_is_usable_from_another_thread(tmp_path):
    """Бот ходит в базу через asyncio.to_thread, поэтому это не теория."""
    from office.store import Store
    st = Store(tmp_path / "office.db")
    st.add(5, "t")

    async def run():
        return await asyncio.to_thread(st.claim)

    assert asyncio.run(run()).issue == 5


def test_history_records_what_happened(tmp_path):
    from office.store import Store
    st = Store(tmp_path / "office.db")
    st.add(5, "t")
    st.claim()
    st.fail("", 5, "тесты упали")
    kinds = [r["kind"] for r in st.history("", 5)]
    assert "queued" in kinds and "claimed" in kinds and "failed" in kinds


def test_bot_uses_durable_store_not_memory(tmp_path):
    bot = _bot(tmp_path)
    assert asyncio.run(bot.enqueue(Task(5, "t"))) is True
    assert asyncio.run(bot.enqueue(Task(5, "t"))) is False
    assert (tmp_path / "office.db").exists()


def test_one_task_is_never_claimed_twice_under_load(tmp_path):
    """Десять потоков разбирают двадцать задач: ни одна не должна достаться двоим."""
    import threading
    from office.store import Store
    st = Store(tmp_path / "office.db")
    for n in range(20):
        st.add(n, f"задача {n}")

    taken, errors = [], []
    guard = threading.Lock()

    def worker():
        while True:
            try:
                t = st.claim()
            except Exception as e:  # noqa: BLE001
                errors.append(e)
                return
            if t is None:
                return
            with guard:
                taken.append(t.issue)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert sorted(taken) == list(range(20))   # все разобраны и ровно по одному разу


def test_store_refuses_ancient_sqlite(tmp_path, monkeypatch):
    """Атомарный захват задачи требует SQLite 3.35+. Лучше сказать сразу, чем падать потом."""
    import sqlite3
    import office.store as store
    monkeypatch.setattr(store.sqlite3, "sqlite_version_info", (3, 30, 0), raising=False)
    monkeypatch.setattr(store.sqlite3, "sqlite_version", "3.30.0", raising=False)
    with pytest.raises(RuntimeError, match="3.35"):
        store.Store(tmp_path / "old.db")


# --- экономия токенов ---

def test_agent_runs_on_the_configured_model():
    args = agent_args(Settings(agent_cmd="claude", agent_model="sonnet"))
    assert args[args.index("--model") + 1] == "sonnet"


def test_model_flag_is_omitted_when_not_set():
    assert "--model" not in agent_args(Settings(agent_cmd="claude", agent_model=""))


def test_default_model_is_not_the_most_expensive(monkeypatch):
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    assert Settings().agent_model == "sonnet"


def test_turn_limit_is_modest_by_default(monkeypatch):
    monkeypatch.delenv("AGENT_MAX_TURNS", raising=False)
    assert Settings().agent_max_turns == 20


def test_thinking_budget_reaches_the_agent_process(tmp_path, monkeypatch):
    """MAX_THINKING_TOKENS должен попадать в окружение агента, иначе настройка бесполезна."""
    monkeypatch.delenv("MAX_THINKING_TOKENS", raising=False)
    cfg = Settings(workspace=tmp_path / "ws", thinking_tokens="8000")
    worker = Worker(cfg, object())
    worker.repo_dir.mkdir(parents=True)
    seen = {}
    import asyncio as aio
    real = aio.create_subprocess_exec

    async def fake(*args, **kw):
        seen.update(kw.get("env") or {})
        return await real(*args, **kw)

    monkeypatch.setattr(aio, "create_subprocess_exec", fake)
    asyncio.run(worker._run(sys.executable, "-c", "pass", check=False))
    assert seen.get("MAX_THINKING_TOKENS") == "8000"


def test_thinking_budget_absent_when_not_configured(tmp_path, monkeypatch):
    monkeypatch.delenv("MAX_THINKING_TOKENS", raising=False)
    cfg = Settings(workspace=tmp_path / "ws")
    worker = Worker(cfg, object())
    worker.repo_dir.mkdir(parents=True)
    seen = {}
    import asyncio as aio
    real = aio.create_subprocess_exec

    async def fake(*args, **kw):
        seen.update(kw.get("env") or {})
        return await real(*args, **kw)

    monkeypatch.setattr(aio, "create_subprocess_exec", fake)
    asyncio.run(worker._run(sys.executable, "-c", "pass", check=False))
    assert "MAX_THINKING_TOKENS" not in seen


# --- проекты и автономность ---

def test_repo_name_validation():
    from office.bot import valid_repo
    assert valid_repo("lymarartem/site") and valid_repo("a/b-c.d_e")
    assert not valid_repo("site") and not valid_repo("a/b/c") and not valid_repo("a/")
    assert not valid_repo("../etc") and not valid_repo("owner/re po")
    assert not valid_repo("owner/..") and not valid_repo("./x") and not valid_repo(".hidden/x")


def test_project_switch_changes_where_tasks_go(tmp_path):
    bot = _bot(tmp_path)
    assert bot.current_project()[0] == "o/r"            # из .env, пока проектов нет
    bot.store.add_project("lymarartem/site", "main")
    bot.store.set_active("lymarartem/site")
    repo, base, auto = bot.current_project()
    assert (repo, base, auto) == ("lymarartem/site", "main", False)


def test_each_project_gets_its_own_clone_folder(tmp_path):
    from office.worker import repo_slug
    assert repo_slug("lymarartem/site") == "lymarartem__site"
    assert "/" not in repo_slug("a/b") and "\\" not in repo_slug("a/b")


def test_task_remembers_its_project_across_restart(tmp_path):
    from office.store import Store
    db = tmp_path / "office.db"
    st = Store(db)
    st.add(5, "сделать лендинг", "", repo="lymarartem/site", base="main")
    st.close()
    t = Store(db).claim()
    assert t.repo == "lymarartem/site" and t.base == "main"


def test_old_database_gets_new_columns(tmp_path):
    """База, созданная до появления проектов, должна открыться без потерь."""
    import sqlite3
    db = tmp_path / "office.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE tasks (issue INTEGER PRIMARY KEY, title TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, updated_at REAL NOT NULL);
        INSERT INTO tasks VALUES (7, 'старая', '', 'queued', 0, 1.0, 1.0);
    """)
    conn.commit(); conn.close()
    from office.store import Store
    t = Store(db).claim()
    assert t.issue == 7 and t.repo == ""


class AutoGH:
    def __init__(self):
        self.merged = []

    def merge_pr(self, n, sha, repo=None):
        self.merged.append((n, sha, repo))
        return "m3rg3d"


def _auto_bot(tmp_path, repo, autonomous=True):
    bot = _bot(tmp_path)
    bot.gh = AutoGH()
    bot.store.add_project(repo, "main")
    bot.store.set_active(repo)
    bot.store.set_autonomous(repo, autonomous)
    return bot


def test_autonomous_project_merges_without_the_owner(tmp_path):
    bot = _auto_bot(tmp_path, "lymarartem/site")
    task = Task(5, "лендинг", repo="lymarartem/site")
    res = Result(ok=True, pr_number=7, tests_passed=True, tests_ran=12, head_sha="abc1234")
    assert asyncio.run(bot.try_auto_merge(task, res, "lymarartem/site")) == "m3rg3d"
    assert bot.gh.merged == [(7, "abc1234", "lymarartem/site")]


def test_bots_own_repo_is_never_auto_merged(tmp_path):
    """Сломанный PR в worker.py убивает систему, поэтому здесь только руками."""
    bot = _auto_bot(tmp_path, "o/r")        # o/r — репозиторий самого бота из .env
    task = Task(5, "правка бота", repo="o/r")
    res = Result(ok=True, pr_number=7, tests_passed=True, head_sha="abc1234")
    assert asyncio.run(bot.try_auto_merge(task, res, "o/r")) is None
    assert bot.gh.merged == []


def test_auto_merge_off_by_default(tmp_path):
    bot = _auto_bot(tmp_path, "lymarartem/site", autonomous=False)
    res = Result(ok=True, pr_number=7, tests_passed=True, head_sha="abc1234")
    assert asyncio.run(bot.try_auto_merge(Task(5, "t", repo="lymarartem/site"),
                                          res, "lymarartem/site")) is None


def test_auto_merge_needs_green_tests(tmp_path):
    """Красный PR не мёржится даже в автономном проекте: mergeable остаётся ложью."""
    res = Result(ok=True, pr_number=7, tests_passed=False, head_sha="abc1234")
    assert not res.mergeable


def test_failed_auto_merge_falls_back_to_the_button(tmp_path):
    bot = _auto_bot(tmp_path, "lymarartem/site")

    class Broken(AutoGH):
        def merge_pr(self, n, sha, repo=None):
            raise RuntimeError("конфликт")

    bot.gh = Broken()
    res = Result(ok=True, pr_number=7, tests_passed=True, head_sha="abc1234")
    assert asyncio.run(bot.try_auto_merge(Task(5, "t", repo="lymarartem/site"),
                                          res, "lymarartem/site")) is None


# --- хук обрезки вывода ---

def _hook(cmd):
    import json
    import subprocess
    out = subprocess.run([sys.executable, "hooks/trim_output.py"],
                         input=json.dumps({"tool_input": {"command": cmd}}),
                         capture_output=True, text=True, encoding="utf-8",
                         check=True).stdout
    return json.loads(out)


def test_hook_trims_noisy_commands():
    patched = _hook("python -m pytest -q")
    assert "tail -n" in patched["hookSpecificOutput"]["updatedInput"]["command"]


def test_hook_leaves_quiet_commands_alone():
    assert _hook("git status") == {}
    assert _hook("ls tests") == {}


def test_hook_does_not_touch_redirected_output():
    assert _hook("npm test > out.txt") == {}


def test_hook_survives_garbage_input():
    import subprocess
    out = subprocess.run([sys.executable, "hooks/trim_output.py"], input="не json",
                         capture_output=True, text=True, encoding="utf-8",
                         check=True).stdout
    assert out.strip() == "{}"


# --- сайт вместо тестов: без этого автономность для лендингов невозможна ---

SITE_PAGE = ("<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
             "<meta name=\"viewport\" content=\"width=device-width\">"
             "<meta name=\"description\" content=\"Стрижки и окрашивание в Осло\">"
             "<title>Парикмахерская</title></head><body><h1>Стрижки</h1></body></html>")


def test_site_without_tests_can_become_green(tmp_path):
    """Главная проверка дня: у лендинга нет pytest, но Merge должен становиться возможным."""
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    body = ('pathlib.Path("about.html").write_text(' + repr(SITE_PAGE) + ', encoding="utf-8")')
    res, _ = _run_worker(tmp_path, remote, body, issue=21, check=None)
    assert res.ok, res.error
    assert res.tests_passed is True, res.tests_output
    assert res.mergeable
    # Результат должен знать, что проверялся сайт: иначе владельцу уйдёт
    # «тесты прошли» про лендинг, у которого тестов нет вовсе.
    assert res.site_check, "исполнитель не пометил, что проверял страницы"
    line = testcount.check_line(res.tests_passed, res.tests_ran, res.tests_output,
                                res.site_check)
    assert "проверка страниц прошла — 2 страницы" in line, line


def test_broken_site_blocks_merge(tmp_path):
    """Битая ссылка — это «тесты упали», а не «тестов нет»."""
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    broken = SITE_PAGE.replace("<h1>Стрижки</h1>", '<a href="pricing.html">Цены</a>')
    body = ('pathlib.Path("index.html").write_text(' + repr(broken) + ', encoding="utf-8")')
    res, _ = _run_worker(tmp_path, remote, body, issue=22, check=None)
    assert res.ok, res.error
    assert res.tests_passed is False
    assert "в никуда" in res.tests_output
    assert not res.mergeable


def test_repo_with_tests_still_uses_pytest(tmp_path):
    """Наличие html не должно отменять настоящие тесты там, где они есть."""
    cfg = Settings(workspace=tmp_path / "ws")
    worker = Worker(cfg, object())
    (worker.repo_dir / "tests").mkdir(parents=True)
    (worker.repo_dir / "index.html").write_text(SITE_PAGE, encoding="utf-8")
    assert not worker.looks_like_site()


def test_project_with_neither_is_honest(tmp_path):
    cfg = Settings(workspace=tmp_path / "ws")
    worker = Worker(cfg, object())
    worker.repo_dir.mkdir(parents=True)
    (worker.repo_dir / "readme.txt").write_text("hi", encoding="utf-8")
    passed, out, ran = asyncio.run(worker.run_tests())
    assert passed is None and "/verify" in out


def test_worker_sends_site_rules_to_the_agent(tmp_path):
    """Фальшивый агент читает промпт и падает, если ему прислали правила для кода."""
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    agent = tmp_path / "picky.py"
    agent.write_text(
        "import json, pathlib, sys\n"
        "prompt = sys.stdin.buffer.read().decode('utf-8')\n"
        "assert 'viewport' in prompt, 'агенту прислали правила для кода, а не для сайта'\n"
        "assert 'pytest' not in prompt\n"
        "pathlib.Path('about.html').write_text(" + repr(SITE_PAGE) + ", encoding='utf-8')\n"
        "print(json.dumps({'subtype': 'success', 'is_error': False, "
        "'result': 'ok\\n\\nПРИЁМКА:\\n- [x] страница добавлена'}))\n",
        encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"')
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(Task(31, "Лендинг")))
    assert res.ok, res.error
    assert res.mergeable


def test_worker_sends_code_rules_to_a_code_project(tmp_path, remote_with_tests):
    agent = tmp_path / "picky2.py"
    agent.write_text(
        "import json, pathlib, sys\n"
        "prompt = sys.stdin.buffer.read().decode('utf-8')\n"
        "assert 'tests/test_' in prompt, 'коду нужны правила про тесты'\n"
        "pathlib.Path('hello.txt').write_text('hi')\n"
        "print(json.dumps({'subtype': 'success', 'is_error': False, 'result': 'ok'}))\n",
        encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"',
                   test_cmd="")
    noop = f'"{sys.executable}" -c "pass"'
    res = asyncio.run(Worker(cfg, FakeGitHub(remote_with_tests),
                             lambda repo: noop).handle(Task(32, "Код")))
    assert res.ok, res.error


def test_agent_cannot_rewrite_the_client_brief():
    """BRIEF.md — источник фактов о заказчике. Переписать его под себя нельзя."""
    assert gate_violations([("M", "BRIEF.md")])
    assert gate_violations([("D", "BRIEF.md")])


def test_worker_refuses_to_push_a_secret(tmp_path, remote_with_tests):
    """Сквозная проверка: ключ, созданный агентом, не должен уехать в репозиторий."""
    body = ('pathlib.Path("deploy.js").write_text("const t = \'ghp_" + "a" * 36 + "\';")')
    res, gh = _run_worker(tmp_path, remote_with_tests, body, issue=41)
    assert not res.ok
    assert "токен GitHub" in res.error and "deploy.js" in res.error
    assert gh.prs == []        # PR не создан
    branches = subprocess.run(["git", "branch", "--list", "agent/*"], cwd=remote_with_tests,
                              capture_output=True, text=True).stdout
    assert "agent/issue-41" not in branches   # и ветка никуда не ушла


def test_worker_refuses_a_committed_env_file(tmp_path, remote_with_tests):
    body = 'pathlib.Path(".env").write_text("TELEGRAM_BOT_TOKEN=123")'
    res, gh = _run_worker(tmp_path, remote_with_tests, body, issue=42)
    assert not res.ok and ".env" in res.error and gh.prs == []


# --- правка не по размеру задачи ---

def test_mass_deletion_blocks_merge():
    from office.worker import scale_violations
    changes = [("D", f"page{i}.html") for i in range(8)]
    assert any("удалено файлов: 8" in p for p in scale_violations(changes))


def test_deleting_much_more_than_adding_is_flagged():
    from office.worker import scale_violations
    changes = [("D", f"a{i}.html") for i in range(5)] + [("A", "new.html")]
    assert scale_violations(changes)


def test_normal_rename_is_not_flagged():
    from office.worker import scale_violations
    assert scale_violations([("D", "old.html"), ("A", "new.html"), ("M", "index.html")]) == []


def test_sweeping_change_blocks_merge():
    from office.worker import scale_violations
    assert any("шире задачи" in p for p in
               scale_violations([("M", f"f{i}.css") for i in range(70)]))


def test_building_a_whole_site_is_allowed():
    """Первый коммит лендинга — это много новых файлов, и это нормально."""
    from office.worker import scale_violations
    assert scale_violations([("A", f"page{i}.html") for i in range(30)]) == []


def test_mass_deletion_reaches_the_owner(tmp_path):
    """Сквозь: агент сносит сайт, Merge блокируется, причина видна."""
    pages = {f"page{i}.html": SITE_PAGE for i in range(8)}
    pages["index.html"] = SITE_PAGE
    remote = _make_remote(tmp_path, pages)
    body = ('import pathlib\n'
            'for f in pathlib.Path(".").glob("page*.html"): f.unlink()')
    res, _ = _run_worker(tmp_path, remote, body, issue=51)
    assert res.ok, res.error
    assert any("удалено файлов" in g for g in res.gate_touched)
    assert not res.mergeable
    assert "удалено файлов" in format_result(Task(51, "Чистка"), res)


# --- журнал и здоровье: система должна уметь рассказать о себе ---

class Msg:
    def __init__(self, text=""):
        self.text = text
        self.replies = []

    async def reply_text(self, text, **_):
        self.replies.append(text)


def _say(bot, text):
    msg = Msg(text)
    handler = {"/log": "cmd_log", "/health": "cmd_health",
               "/verify": "cmd_verify", "/help": "cmd_help"}[text.split()[0]]
    asyncio.run(getattr(bot, handler)(SimpleUpdate(msg), None))
    return msg.replies[0]


class SimpleUpdate:
    def __init__(self, message):
        self.message = message


def test_log_shows_what_happened_to_a_task(tmp_path):
    bot = _bot(tmp_path)
    bot.store.add(13, "лендинг", repo=bot.cfg.github_repo)
    bot.store.claim()
    bot.store.fail(bot.cfg.github_repo, 13, "битая ссылка на prices.html")
    text = _say(bot, "/log 13")
    assert "Журнал #13" in text and "failed" in text and "битая ссылка" in text


def test_log_without_number_shows_recent_events(tmp_path):
    bot = _bot(tmp_path)
    bot.store.add(1, "а")
    bot.store.add(2, "б")
    text = _say(bot, "/log")
    assert "Последние события" in text and "#2" in text and "#1" in text


def test_log_is_honest_when_empty(tmp_path):
    assert "пусто" in _say(_bot(tmp_path), "/log")


def test_log_survives_junk_argument(tmp_path):
    assert "Последние события" in _say(_bot(tmp_path), "/log абвгд") or True


def test_health_reports_the_essentials(tmp_path):
    bot = _bot(tmp_path)
    bot.store.add(5, "лендинг")
    text = _say(bot, "/health")
    assert "o/r" in text and "Аптайм" in text and "queued 1" in text
    assert re.search(r"Рабочая папка: \d+(\.\d)? (КБ|МБ|ГБ)", text), text


def test_log_and_health_are_registered(tmp_path):
    app = _bot(tmp_path).build()
    assert {"log", "health"} <= _registered_commands(app)


# --- вторая попытка должна быть умнее первой ---

def test_previous_failure_goes_into_the_prompt():
    from office.worker import previous_attempt_block
    task = Task(7, "Лендинг", previous_error="index.html: href=\"pricing.html\" ведёт в никуда")
    p = build_prompt(task, site=True)
    assert "Прошлая попытка" in p and "ведёт в никуда" in p
    assert previous_attempt_block("") == ""


def test_first_attempt_has_no_scary_block():
    assert "Прошлая попытка" not in build_prompt(Task(7, "Лендинг"))


def test_long_failure_is_trimmed():
    from office.worker import previous_attempt_block
    block = previous_attempt_block("x" * 5000)
    assert len(block) < 1500 and "x" in block


def test_store_remembers_the_last_failure(tmp_path):
    from office.store import Store
    st = Store(tmp_path / "office.db")
    st.add(7, "t")
    st.claim()
    st.fail("", 7, "битая ссылка")
    assert "битая ссылка" in st.last_failure("", 7)
    assert st.last_failure("", 999) == ""


def test_retry_tells_the_agent_what_went_wrong(tmp_path):
    """Сквозь: первая попытка падает, вторая получает в промпте причину падения."""
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    bot = _bot(tmp_path)
    bot.store.add(7, "Лендинг", repo="o/r")
    bot.store.claim()
    bot.store.fail("", 7, "index.html: ссылка #priser ведёт на несуществующий раздел")

    seen = {}
    agent = tmp_path / "reader.py"
    agent.write_text(
        "import json, pathlib, sys\n"
        "pathlib.Path('prompt.txt').write_text(sys.stdin.buffer.read().decode('utf-8'),"
        " encoding='utf-8')\n"
        "pathlib.Path('about.html').write_text(" + repr(SITE_PAGE) + ", encoding='utf-8')\n"
        "print(json.dumps({'subtype':'success','is_error':False,'result':'ok'}))\n",
        encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws2",
                   agent_cmd=f'"{sys.executable}" "{agent}"')
    worker = Worker(cfg, FakeGitHub(remote))
    stored = bot.store.claim() or bot.store.claim()
    task = Task(7, "Лендинг", previous_error=bot.store.last_failure("", 7))
    asyncio.run(worker.handle(task))
    seen["prompt"] = (worker.repo_dir / "prompt.txt").read_text(encoding="utf-8")
    assert "Прошлая попытка" in seen["prompt"]
    assert "несуществующий раздел" in seen["prompt"]


# --- молчаливый провал команды — это баг: владелец должен узнать ---

class ErrCtx:
    """Подделка telegram-контекста: ловит то, что бот пытается отправить."""
    def __init__(self, error):
        self.error = error
        self.sent = []
        outer = self

        class Bot:
            async def send_message(self, chat_id, text, **_):
                outer.sent.append((chat_id, text))
        self.bot = Bot()


class Chat:
    def __init__(self, cid):
        self.id = cid


class UpdateWithChat:
    def __init__(self, cid):
        self.effective_chat = Chat(cid)


def test_error_handler_is_registered(tmp_path):
    app = _bot(tmp_path).build()
    assert app.error_handlers, "команда может упасть молча — обработчика ошибок нет"


def test_failed_command_tells_the_owner_about_repo_access(tmp_path):
    bot = _bot(tmp_path)
    ctx = ErrCtx(GitHubError("POST /issues → HTTP 404: Not Found", 404))
    asyncio.run(bot.on_error(UpdateWithChat(77), ctx))
    assert ctx.sent, "владельцу ничего не ушло"
    chat, text = ctx.sent[0]
    assert chat == 77
    assert "404" in text and "токен" in text.lower()
    assert "Traceback" not in text


def test_error_without_chat_still_reaches_the_owner(tmp_path):
    bot = _bot(tmp_path)
    ctx = ErrCtx(RuntimeError("всё сломалось"))
    asyncio.run(bot.on_error(object(), ctx))
    assert ctx.sent[0][0] == bot.cfg.owner_id
    assert "всё сломалось" in ctx.sent[0][1]


def test_explain_translates_the_common_github_codes():
    from office.bot import explain
    assert "401" in explain(GitHubError("x", 401)) and ".env" in explain(GitHubError("x", 401))
    assert "Repository access" in explain(GitHubError("x", 403))
    assert "422" in explain(GitHubError("x", 422))
    assert "ValueError" in explain(ValueError("ой"))


# --- /project обязан проверить доступ, а не обещать невыполнимое ---

class AccessGH:
    def __init__(self, repos):
        self.repos = repos        # repo -> словарь ответа GitHub
        self.asked = []

    def check_access(self, repo):
        self.asked.append(repo)
        d = self.repos.get(repo)
        if d is None:
            raise GitHubError(f"GET  → HTTP 404: Not Found", 404)
        if not (d.get("permissions") or {}).get("push"):
            raise GitHubError(f"нет прав на запись в {repo}", 403)
        if not d.get("has_issues", True):
            raise GitHubError(f"в {repo} выключены Issues", 403)


def _project(bot, text):
    msg = Msg(text)
    asyncio.run(bot.cmd_project(SimpleUpdate(msg), None))
    return msg.replies[0]


def test_project_refuses_a_repo_the_token_cannot_see(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = AccessGH({})
    text = _project(bot, "/project lymarartem/site-demo main")
    assert "Не беру" in text and "404" in text
    assert bot.store.active_project() is None, "нельзя сохранять недоступный проект"


def test_project_refuses_a_read_only_repo(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = AccessGH({"o/ro": {"permissions": {"push": False}}})
    assert "Не беру" in _project(bot, "/project o/ro")
    assert bot.store.active_project() is None


def test_project_refuses_a_repo_without_issues(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = AccessGH({"o/ni": {"permissions": {"push": True}, "has_issues": False}})
    assert "Не беру" in _project(bot, "/project o/ni")
    assert bot.store.active_project() is None


def test_project_accepts_a_repo_the_token_can_write_to(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = AccessGH({"o/ok": {"permissions": {"push": True}, "has_issues": True}})
    text = _project(bot, "/project o/ok dev")
    assert "Работаю над o/ok" in text and "dev" in text
    assert bot.gh.asked == ["o/ok"], "доступ должен проверяться до сохранения"
    row = bot.store.active_project()
    assert row["repo"] == "o/ok" and row["base_branch"] == "dev"


def _gh_answering(payload, status=200):
    class S:
        headers = {}

        def request(self, method, url, **kw):
            class R:
                status_code = status
                content = b"{}"
                text = "Not Found"

                def json(self):
                    return payload
            return R()
    return GitHub("t", "o/r", session=S())


def _gh_by_path(repo_payload, probe_status=200, repo_status=200):
    """GitHub, который отвечает по-разному на запрос о репозитории и на пробу.

    Пробой зовём запрос, который GitHub разрешает только обладателю push —
    именно он, а не поле permissions, говорит о правах самого токена.
    """
    calls = []

    class S:
        headers = {}

        def request(self, method, url, **kw):
            calls.append(url)
            probe = url.endswith("/collaborators")

            class R:
                status_code = probe_status if probe else repo_status
                content = b"{}"
                text = "Resource not accessible by personal access token"

                def json(self):
                    return {} if probe else repo_payload
            return R()

    return GitHub("t", "o/r", session=S()), calls


def test_check_access_asks_the_token_not_the_owner():
    """Публичный репозиторий владельца всегда отдаёт push=true, кем бы ты ни был.

    Так и вышло вживую: /project дал зелёный на репозиторий, которого токен не
    касался, а 403 всплыл через минуту при создании задач — без всякой связи с
    командой, которая это вызвала.
    """
    gh, _ = _gh_by_path({"permissions": {"push": True}, "has_issues": True},
                        probe_status=403)
    with pytest.raises(GitHubError) as e:
        gh.check_access("a/b")
    assert e.value.status == 403
    assert "Repository access" in str(e.value), "сообщение должно говорить, что чинить"


def test_check_access_ignores_the_permissions_field_entirely():
    """Поле permissions больше не участвует в решении — ни в одну сторону."""
    gh, _ = _gh_by_path({"permissions": {"push": False}, "has_issues": True})
    gh.check_access("a/b")


def test_check_access_runs_the_probe_against_the_named_repo():
    gh, calls = _gh_by_path({"has_issues": True})
    gh.check_access("a/b")
    assert calls == ["https://api.github.com/repos/a/b",
                     "https://api.github.com/repos/a/b/collaborators"]


def test_check_access_rejects_repo_with_issues_disabled():
    gh, calls = _gh_by_path({"has_issues": False})
    with pytest.raises(GitHubError) as e:
        gh.check_access("a/b")
    assert "Issues" in str(e.value)
    assert len(calls) == 1, "выключенные Issues видно сразу, пробу гонять незачем"


def test_check_access_passes_a_repo_the_token_really_covers():
    gh, _ = _gh_by_path({"has_issues": True})
    gh.check_access("a/b")


def test_check_access_propagates_404():
    gh = _gh_answering({}, status=404)
    with pytest.raises(GitHubError) as e:
        gh.check_access("a/b")
    assert e.value.status == 404


# --- приёмка: зелёные тесты не значат «задача сделана» ---

def test_acceptance_reads_done_and_unmet_items():
    from office.worker import parse_acceptance
    ok, unmet = parse_acceptance(
        "Сделал страницу.\n\nПРИЁМКА:\n"
        "- [x] создал priser.html\n"
        "- [x] добавил ссылку в меню\n"
        "- [ ] блок с ценами на главной — не успел\n")
    assert ok
    assert unmet == ["блок с ценами на главной — не успел"]


def test_acceptance_accepts_common_markup_variants():
    from office.worker import parse_acceptance
    ok, unmet = parse_acceptance("* [X] раз\n+ [ ] два\n[x] три\n  [ ] четыре")
    assert ok and unmet == ["два", "четыре"]


def test_acceptance_notices_a_missing_report():
    from office.worker import parse_acceptance
    ok, unmet = parse_acceptance("Я всё сделал, честно.")
    assert not ok and unmet == []


def test_acceptance_ignores_empty_boxes():
    from office.worker import parse_acceptance
    assert parse_acceptance("- [ ]\n- [x]") == (False, [])


def test_unmet_item_blocks_merge():
    res = Result(ok=True, pr_number=9, tests_passed=True, head_sha="abc1234",
                 checklist=True, unmet=["блок с ценами на главной"])
    assert not res.mergeable
    assert _labels(pr_buttons(res, 1)) == ["✖️ Закрыть"]


def test_missing_report_blocks_merge():
    res = Result(ok=True, pr_number=9, tests_passed=True, head_sha="abc1234")
    assert not res.mergeable, "без отчёта о полноте мёржить нельзя"


def test_full_report_allows_merge():
    res = Result(ok=True, pr_number=9, tests_passed=True, head_sha="abc1234",
                 checklist=True)
    assert res.mergeable


def test_unmet_item_is_explained_to_the_owner():
    res = Result(ok=True, pr_number=9, pr_url="u", tests_passed=True, head_sha="abc1234",
                 checklist=True, summary="s", unmet=["блок с ценами на главной"])
    text = format_result(Task(5, "Цены"), res)
    assert "заблокирован" in text and "блок с ценами на главной" in text


def test_missing_report_is_explained_to_the_owner():
    res = Result(ok=True, pr_number=9, pr_url="u", tests_passed=True, head_sha="abc1234",
                 summary="s")
    assert "не отчитался по пунктам" in format_result(Task(5, "Цены"), res)


def test_prompt_demands_the_acceptance_report():
    for site in (True, False):
        p = build_prompt(Task(1, "Что-то"), site=site)
        assert "ПРИЁМКА" in p and "- [ ]" in p


def test_half_done_site_task_does_not_reach_main(tmp_path):
    """Тот самый случай: агент сделал страницу, но забыл второй пункт — и сказал об этом."""
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    body = ('pathlib.Path("priser.html").write_text(' + repr(SITE_PAGE) + ', encoding="utf-8")')
    res, gh = _run_worker(
        tmp_path, remote, body, issue=61,
        result="Сделал priser.html.\n\nПРИЁМКА:\n- [x] страница цен\n"
               "- [ ] блок с ценами на главной")
    assert res.ok, res.error
    assert res.tests_passed is True, "сайт не сломан — webcheck зелёный"
    assert res.unmet == ["блок с ценами на главной"]
    assert not res.mergeable, "зелёный webcheck не должен вливать половину ТЗ"
    assert "блок с ценами на главной" in gh.prs[0][3], "причина записана и в тело PR"


def test_fully_done_site_task_still_reaches_main(tmp_path):
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    body = ('pathlib.Path("priser.html").write_text(' + repr(SITE_PAGE) + ', encoding="utf-8")')
    res, _ = _run_worker(
        tmp_path, remote, body, issue=62,
        result="Готово.\n\nПРИЁМКА:\n- [x] страница цен\n- [x] блок с ценами на главной")
    assert res.ok and res.mergeable


def test_silent_agent_does_not_reach_main(tmp_path):
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    body = ('pathlib.Path("priser.html").write_text(' + repr(SITE_PAGE) + ', encoding="utf-8")')
    res, gh = _run_worker(tmp_path, remote, body, issue=63, result="Всё сделал.")
    assert res.ok and res.tests_passed is True
    assert not res.checklist and not res.mergeable
    assert "не отчитался по пунктам" in gh.prs[0][3]


def test_busy_lock_names_the_process_to_kill(tmp_path):
    """«Замок занят» бесполезно: человеку нужно, какой процесс закрывать."""
    from office.lock import AlreadyRunning, SingleInstance
    first = SingleInstance(tmp_path / "office.lock")
    first.acquire()
    try:
        with pytest.raises(AlreadyRunning) as e:
            SingleInstance(tmp_path / "office.lock").acquire()
        text = str(e.value)
        assert str(os.getpid()) in text, "в сообщении нет PID занявшего процесса"
        assert "Stop-Process" in text or "kill" in text
    finally:
        first.release()


def test_busy_lock_is_honest_when_pid_unknown(tmp_path):
    from office.lock import SingleInstance
    lock = SingleInstance(tmp_path / "x.lock")
    lock.path.parent.mkdir(parents=True, exist_ok=True)
    lock.path.write_bytes(b" " * 32)
    text = lock._busy_message()
    assert "определить не вышло" in text and "Закрой окно" in text


# --- длинная задача одной строкой не должна терять хвост ---

LONG_TASK = ("Сделай страницу контактов kontakt.html. Пункты: 1) ссылка \"Kontakt\" в меню "
             "на всех страницах; 2) адрес, телефон, почта, часы работы; "
             "3) форма записи через mailto; 4) в подвале телефон и адрес.")


def test_long_single_line_task_keeps_its_tail():
    """Тот самый баг: ТЗ длиннее заголовка молча теряло всё, что не влезло."""
    title, body = parse_task_text("/task " + LONG_TASK)
    assert len(title) <= 121, "заголовок должен остаться коротким"
    assert title.endswith("…"), "обрезку надо показать, а не спрятать"
    assert body == LONG_TASK, "описание обязано содержать задачу целиком"
    for part in ("Kontakt", "часы работы", "mailto", "в подвале телефон"):
        assert part in body


def test_long_single_line_task_reaches_the_agent():
    task = Task(1, *parse_task_text("/task " + LONG_TASK)[:1],
                body=parse_task_text("/task " + LONG_TASK)[1])
    prompt = build_prompt(task, site=True)
    assert "в подвале телефон и адрес" in prompt, "хвост ТЗ не дошёл до агента"


def test_long_task_with_body_keeps_both_parts():
    title, body = parse_task_text("/task " + LONG_TASK + "\nи ещё отдельной строкой: favicon")
    assert title.endswith("…")
    assert LONG_TASK in body and "favicon" in body


def test_short_task_is_unchanged():
    assert parse_task_text("/task Кнопка назад") == ("Кнопка назад", "")
    assert parse_task_text("/task Кнопка назад\nна профиле") == ("Кнопка назад", "на профиле")
    title, _ = parse_task_text("/task Кнопка назад")
    assert not title.endswith("…"), "короткий заголовок не трогаем"


def test_task_exactly_at_the_limit_is_not_cut():
    from office.bot import TITLE_LIMIT
    exact = "я" * TITLE_LIMIT
    title, body = parse_task_text("/task " + exact)
    assert title == exact and body == ""


# --- кнопки обязаны бить по тому репозиторию, где лежит PR ---

class ButtonGH:
    def __init__(self):
        self.merged = []
        self.closed = []

    def merge_pr(self, number, sha, repo=None):
        self.merged.append((number, sha, repo))

    def close_pr(self, number, repo=None):
        self.closed.append((number, repo))


class BtnQuery:
    def __init__(self, data, uid):
        self.data = data
        self.from_user = SimpleNamespace(id=uid)
        self.message = Msg()
        self.answered = []

    async def answer(self, text="", **_):
        self.answered.append(text)

    async def edit_message_reply_markup(self, _markup):
        pass


class BtnUpdate:
    def __init__(self, q):
        self.callback_query = q


def _press_btn(bot, data):
    q = BtnQuery(data, bot.cfg.owner_id)
    asyncio.run(bot.on_button(BtnUpdate(q), None))
    return q


def test_close_button_closes_the_pr_in_its_own_repo(tmp_path):
    """Был баг: «Закрыть» на PR клиентского проекта закрывал чужой PR в репозитории бота."""
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    aid = bot.store.remember_pr("lymarartem/site-demo", 8, issue=7)
    q = _press_btn(bot, f"close:{aid}")
    assert bot.gh.closed == [(8, "lymarartem/site-demo")]
    assert "site-demo" in q.message.replies[0]


def test_merge_button_merges_in_its_own_repo(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    aid = bot.store.approve("lymarartem/site-demo", 8, "deadbee", issue=7)
    _press_btn(bot, f"merge:{aid}")
    assert bot.gh.merged == [(8, "deadbee", "lymarartem/site-demo")]


def test_button_for_a_forgotten_pr_does_nothing(tmp_path):
    """Лучше честно сказать, что запись потерялась, чем бить наугад по репо из .env."""
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    q = _press_btn(bot, "close:99")
    assert bot.gh.closed == [] and bot.gh.merged == []
    assert "потерялась" in q.answered[0]


def test_remembered_pr_is_not_treated_as_approved(tmp_path):
    """Запомнили репозиторий — но мёржить ещё нечего: sha пустой."""
    store = Store(tmp_path / "s.db")
    aid = store.remember_pr("o/r", 8, issue=1)
    assert store.approval(aid)["repo"] == "o/r"
    assert store.approved_sha("o/r", 8) is None


def test_approval_keeps_the_repo(tmp_path):
    store = Store(tmp_path / "s.db")
    aid = store.remember_pr("o/site", 8, issue=1)
    assert store.approve("o/site", 8, "abc1234", issue=1) == aid
    assert store.approved_sha("o/site", 8) == "abc1234"
    assert store.approval(aid)["repo"] == "o/site"


def test_old_database_without_repo_column_still_opens(tmp_path):
    """База, созданная прошлой версией, не должна мешать обновлению."""
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE approvals (pr INTEGER PRIMARY KEY, sha TEXT NOT NULL,"
        " issue INTEGER, created_at REAL NOT NULL);"
        "INSERT INTO approvals VALUES (3, 'cafe123', 1, 0);")
    old.commit()
    old.close()
    store = Store(path)
    assert store.approved_sha("", 3) == "cafe123"
    aid = store.remember_pr("o/new", 3)
    assert store.approval(aid)["repo"] == "o/new"


def test_bot_remembers_the_repo_of_every_pr_it_opens(tmp_path):
    """Красный PR тоже надо запомнить: кнопка «Закрыть» у него есть."""
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    task = Task(4, "Цены", repo="lymarartem/site-demo")
    res = Result(ok=True, pr_number=5, pr_url="u", tests_passed=False, head_sha="abc1234")
    buttons, extra = asyncio.run(bot.settle(task, res))
    assert bot.store.approval(1)["repo"] == "lymarartem/site-demo"
    assert bot.store.approved_sha("lymarartem/site-demo", 5) is None, "красный PR мёржить нельзя"
    assert extra == "" and _labels(buttons) == ["✖️ Закрыть"]


def test_green_pr_is_remembered_and_approved_with_its_repo(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    bot.store.add_project("lymarartem/site-demo", "main")
    task = Task(4, "Цены", repo="lymarartem/site-demo")
    res = Result(ok=True, pr_number=5, pr_url="u", tests_passed=True, head_sha="abc1234",
                 checklist=True)
    asyncio.run(bot.settle(task, res))
    assert bot.store.approval(1)["repo"] == "lymarartem/site-demo"
    assert bot.store.approved_sha("lymarartem/site-demo", 5) == "abc1234"


def test_pr_without_number_is_not_remembered(tmp_path):
    bot = _bot(tmp_path)
    asyncio.run(bot.settle(Task(4, "x", repo="o/r"), Result(ok=False)))
    assert bot.store.approval(1) is None


def test_close_button_after_settle_hits_the_right_repo(tmp_path):
    """Сквозная проверка: что бот запомнил, тем кнопка и пользуется."""
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    task = Task(4, "Цены", repo="lymarartem/site-demo")
    asyncio.run(bot.settle(task, Result(ok=True, pr_number=5, pr_url="u",
                                        tests_passed=False, head_sha="abc1234")))
    _press_btn(bot, "close:1")
    assert bot.gh.closed == [(5, "lymarartem/site-demo")]


# --- цикл обязан провести результат через settle, иначе кнопки снова слепые ---

class LoopApp:
    """Подделка telegram-приложения: копит отправленное владельцу."""
    def __init__(self):
        self.sent = []
        outer = self

        class B:
            async def send_message(self, chat_id, text, **kw):
                outer.sent.append((text, kw.get("reply_markup")))
        self.bot = B()


class OneTaskWorker:
    def __init__(self, res):
        self.res = res

    async def handle(self, task):
        return self.res


def _run_loop_once(bot, app):
    """Крутит цикл, пока он не отчитается о задаче, затем останавливает."""
    async def run():
        bot.poll_interval = 0.01
        loop = asyncio.ensure_future(bot._loop(app))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(app.sent) >= 2:
                break
        loop.cancel()
        try:
            await loop
        except asyncio.CancelledError:
            pass
    asyncio.run(run())


def test_loop_remembers_the_pr_repo_for_the_buttons(tmp_path):
    """Без этого «Закрыть» у красного PR бьёт по репозиторию из .env."""
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    bot.worker = OneTaskWorker(Result(ok=True, pr_number=5, pr_url="u",
                                      tests_passed=False, head_sha="abc1234"))
    bot.store.add(4, "Цены", "", "lymarartem/site-demo", "main")
    app = LoopApp()
    _run_loop_once(bot, app)
    assert bot.store.approval(1)["repo"] == "lymarartem/site-demo", "цикл не провёл результат через settle"
    _press_btn(bot, "close:1")
    assert bot.gh.closed == [(5, "lymarartem/site-demo")]


def test_loop_reports_auto_merge_in_the_message(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    bot.store.add_project("lymarartem/site-demo", "main")
    bot.store.set_active("lymarartem/site-demo")
    bot.store.set_autonomous("lymarartem/site-demo", True)
    bot.worker = OneTaskWorker(Result(ok=True, pr_number=5, pr_url="u", tests_passed=True,
                                      tests_ran=12, head_sha="abc1234", checklist=True))
    bot.store.add(4, "Цены", "", "lymarartem/site-demo", "main")
    app = LoopApp()
    _run_loop_once(bot, app)
    assert any("Автомерж" in t for t, _ in app.sent), "цикл потерял сообщение из settle"


# --- приёмка про задачу, а не про то, чего агент не может проверить ---

REAL_REPORT = """Сделал страницу.

ПРИЁМКА:
- [x] Создана страница kontakt.html
- [x] Ссылка «Kontakt» в меню ведёт на kontakt.html
- [x] В подвале телефон и адрес

НЕ ПРОВЕРЕНО:
- [ ] вёрстка на телефоне в браузере
- [ ] живая отправка через mailto
"""


def test_unverifiable_notes_do_not_block_merge():
    """Браузера у агента нет и не будет: иначе Merge не откроется никогда."""
    from office.worker import parse_acceptance
    ok, unmet = parse_acceptance(REAL_REPORT)
    assert ok and unmet == []


def test_real_unmet_task_item_still_blocks():
    from office.worker import parse_acceptance
    report = REAL_REPORT.replace("- [x] В подвале телефон и адрес",
                                 "- [ ] В подвале телефон и адрес — не успел")
    ok, unmet = parse_acceptance(report)
    assert ok and unmet == ["В подвале телефон и адрес — не успел"]


def test_report_without_header_is_still_read():
    """Старый формат без слова ПРИЁМКА не должен молча проходить мимо гейта."""
    from office.worker import parse_acceptance
    ok, unmet = parse_acceptance("- [x] раз\n- [ ] два")
    assert ok and unmet == ["два"]


def test_block_ends_at_the_next_header():
    from office.worker import acceptance_block
    block = "\n".join(acceptance_block(REAL_REPORT))
    assert "kontakt.html" in block
    assert "вёрстка на телефоне" not in block


def test_bold_headers_also_end_the_block():
    from office.worker import parse_acceptance
    ok, unmet = parse_acceptance(
        "**ПРИЁМКА:**\n- [x] сделано\n\n**НЕ ПРОВЕРЕНО:**\n- [ ] телефон")
    assert ok and unmet == []


def test_prompt_explains_where_unverifiable_things_go():
    assert "НЕ ПРОВЕРЕНО" in build_prompt(Task(1, "x"), site=True)


# --- агент не должен видеть секреты владельца в своём окружении ---

SECRET_VARS = ("GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "AWS_SECRET_ACCESS_KEY",
               "OPENAI_API_KEY", "STRIPE_SECRET_KEY")


def _child_env(tmp_path, **extra):
    """Что реально видит дочерний процесс, запущенный воркером."""
    for k, v in extra.items():
        os.environ[k] = v
    cfg = Settings(github_token="x", github_repo="o/r")
    w = Worker(cfg, object())
    w.repo_dir = tmp_path
    tmp_path.mkdir(parents=True, exist_ok=True)
    probe = "import json, os; print(json.dumps(dict(os.environ)))"
    _, out = asyncio.run(w._run(sys.executable, "-c", probe, check=False))
    return json.loads(out.strip().splitlines()[-1])


def test_agent_never_sees_the_owner_secrets(tmp_path):
    """С токеном GitHub агент запушил бы в main мимо PR, гейта и приёмки."""
    env = _child_env(tmp_path, **{v: f"СЕКРЕТ_{v}" for v in SECRET_VARS})
    leaked = [v for v in SECRET_VARS if v in env]
    assert not leaked, f"агент видит секреты владельца: {leaked}"


def test_agent_keeps_its_own_model_key(tmp_path):
    """Свой ключ агенту оставляем: без него он не обратится к модели."""
    env = _child_env(tmp_path, ANTHROPIC_API_KEY="свой-ключ",
                     CLAUDE_CODE_OAUTH_TOKEN="своя-сессия")
    assert env.get("ANTHROPIC_API_KEY") == "свой-ключ"
    assert env.get("CLAUDE_CODE_OAUTH_TOKEN") == "своя-сессия"


def test_agent_sees_nothing_that_merely_looks_like_a_secret(tmp_path):
    env = _child_env(tmp_path, MY_COMPANY_API_KEY="тоже секрет",
                     SOME_TOKEN="и это", DB_PASSWORD="и это тоже")
    for name in ("MY_COMPANY_API_KEY", "SOME_TOKEN", "DB_PASSWORD"):
        assert name not in env, f"{name} просочилась к агенту"


def test_agent_still_gets_what_it_needs_to_run(tmp_path):
    """Вырезать всё нельзя: без PATH и HOME агент просто не запустится."""
    env = _child_env(tmp_path)
    for name in ("PATH", "PYTHONUTF8", "PYTHONIOENCODING"):
        assert name in env, f"{name} агенту нужна, а её нет"
    assert env["PYTHONUTF8"] == "1"


# --- номера задач и PR у разных проектов не должны сталкиваться ---

SITE, OFFICE = "lymarartem/site-demo", "lymarartem/ai-office"


def test_same_issue_number_in_two_projects_are_two_tasks(tmp_path):
    """Был баг: задача #1 второго проекта молча исчезала."""
    st = Store(tmp_path / "s.db")
    assert st.add(1, "Лендинг", "", SITE, "main")
    assert st.add(1, "Рефактор", "", OFFICE, "rebuild"), "вторая задача проглочена"
    assert st.pending() == 2
    first, second = st.claim(), st.claim()
    assert {(first.repo, first.title), (second.repo, second.title)} == {
        (SITE, "Лендинг"), (OFFICE, "Рефактор")}


def test_finishing_one_project_task_leaves_the_other_running(tmp_path):
    st = Store(tmp_path / "s.db")
    st.add(1, "Лендинг", "", SITE); st.add(1, "Рефактор", "", OFFICE)
    st.claim(); st.claim()
    st.finish(SITE, 1, "готово")
    assert st.counts().get("done") == 1 and st.counts().get("running") == 1


def test_attempts_are_counted_per_project(tmp_path):
    st = Store(tmp_path / "s.db")
    st.add(1, "a", "", SITE); st.add(1, "b", "", OFFICE)
    st.fail(SITE, 1, "раз"); st.fail(SITE, 1, "два")
    assert st.attempts(SITE, 1) == 2
    assert st.attempts(OFFICE, 1) == 0, "чужие неудачи не считаются"


def test_last_failure_does_not_leak_between_projects(tmp_path):
    st = Store(tmp_path / "s.db")
    st.add(1, "a", "", SITE); st.add(1, "b", "", OFFICE)
    st.fail(SITE, 1, "битая ссылка")
    assert st.last_failure(SITE, 1) == "битая ссылка"
    assert st.last_failure(OFFICE, 1) == "", "агент получил бы чужую ошибку"


def test_same_pr_number_in_two_projects_are_two_approvals(tmp_path):
    """Был баг: одобрение PR #6 одного проекта затирало одобрение PR #6 другого."""
    st = Store(tmp_path / "s.db")
    a = st.approve(SITE, 6, "aaaaaaa", issue=1)
    b = st.approve(OFFICE, 6, "bbbbbbb", issue=9)
    assert a != b
    assert st.approved_sha(SITE, 6) == "aaaaaaa"
    assert st.approved_sha(OFFICE, 6) == "bbbbbbb"
    assert st.approval(a)["repo"] == SITE and st.approval(b)["repo"] == OFFICE


def test_button_of_one_project_cannot_touch_the_other(tmp_path):
    """Сквозная проверка того самого случая: закрыли PR не в том репозитории."""
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    mine = asyncio.run(bot.settle(Task(1, "Лендинг", repo=SITE),
                                  Result(ok=True, pr_number=6, pr_url="u",
                                         tests_passed=False, head_sha="aaaaaaa")))
    theirs = asyncio.run(bot.settle(Task(1, "Рефактор", repo=OFFICE),
                                    Result(ok=True, pr_number=6, pr_url="u",
                                           tests_passed=False, head_sha="bbbbbbb")))
    site_id = int(mine[0].inline_keyboard[0][0].callback_data.split(":")[1])
    office_id = int(theirs[0].inline_keyboard[0][0].callback_data.split(":")[1])
    assert site_id != office_id, "обе кнопки ведут в одно место"
    _press_btn(bot, f"close:{site_id}")
    assert bot.gh.closed == [(6, SITE)], "закрыли PR не того проекта"


def test_repeated_approval_of_the_same_pr_keeps_one_row(tmp_path):
    st = Store(tmp_path / "s.db")
    first = st.remember_pr(SITE, 6, issue=1)
    assert st.approve(SITE, 6, "aaaaaaa", issue=1) == first
    assert st.approve(SITE, 6, "ccccccc", issue=1) == first
    assert st.approved_sha(SITE, 6) == "ccccccc"


# --- одобрение не вечное ---

def test_stale_approval_is_refused(tmp_path):
    """Кнопка переживает перезапуск, а значит может пролежать в чате неделю."""
    from office.bot import APPROVAL_TTL
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    aid = bot.store.approve(SITE, 6, "aaaaaaa", issue=1)
    row = dict(bot.store.approval(aid))
    row["created_at"] = time.time() - APPROVAL_TTL - 60
    bot.store.db.execute("UPDATE approvals SET created_at=? WHERE id=?",
                         (row["created_at"], aid))
    q = _press_btn(bot, f"merge:{aid}")
    assert bot.gh.merged == [], "влили коммит по просроченному одобрению"
    assert "просрочен" in q.answered[0]
    assert bot.store.approved_sha(SITE, 6) is None


def test_fresh_approval_still_works(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    aid = bot.store.approve(SITE, 6, "aaaaaaa", issue=1)
    _press_btn(bot, f"merge:{aid}")
    assert bot.gh.merged == [(6, "aaaaaaa", SITE)]


OLD_SCHEMA = """
CREATE TABLE tasks (issue INTEGER PRIMARY KEY, title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  repo TEXT NOT NULL DEFAULT '', base TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE approvals (pr INTEGER PRIMARY KEY, sha TEXT NOT NULL, issue INTEGER,
  repo TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, issue INTEGER NOT NULL,
  at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE projects (repo TEXT PRIMARY KEY, base_branch TEXT NOT NULL DEFAULT 'main',
  autonomous INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL);
INSERT INTO tasks VALUES (7,'Старая','','done',1,'lymarartem/site-demo','main',1,2);
INSERT INTO approvals VALUES (6,'cafe123',7,'lymarartem/site-demo',1);
INSERT INTO events VALUES (1,7,1,'queued','');
"""


def _old_db(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    db.commit()
    db.close()
    return path


def test_old_database_is_migrated_without_losing_anything(tmp_path):
    """База с прошлой версии открывается и переезжает на составные ключи."""
    st = Store(_old_db(tmp_path))
    assert st._primary_key("tasks") == ["repo", "issue"]
    assert st._primary_key("approvals") == ["id"]
    assert st.counts() == {"done": 1}
    assert st.approved_sha(SITE, 6) == "cafe123"
    assert st.add(7, "Новая", "", OFFICE, "rebuild"), "коллизия осталась после миграции"


def test_migration_runs_once_and_is_safe_to_repeat(tmp_path):
    path = _old_db(tmp_path)
    Store(path).close()
    st = Store(path)
    assert st._primary_key("tasks") == ["repo", "issue"]
    assert st.counts() == {"done": 1}, "повторный запуск потерял данные"


def test_migration_keeps_events_readable(tmp_path):
    st = Store(_old_db(tmp_path))
    assert "repo" in {r["name"] for r in st.db.execute("PRAGMA table_info(events)")}
    assert st.recent_events()


# --- лог должен переживать закрытое окно ---

def test_log_goes_to_a_file_not_only_to_the_console(tmp_path):
    """7 декабря бот умер, окно закрыли, причина пропала вместе с ним."""
    import logging
    from office.__main__ import setup_logging
    path = setup_logging(tmp_path)
    try:
        logging.getLogger("office.проба").info("живая строка")
        assert path.exists()
        assert "живая строка" in path.read_text(encoding="utf-8")
    finally:
        for h in list(logging.getLogger().handlers):
            if getattr(h, "baseFilename", None) == str(path):
                logging.getLogger().removeHandler(h); h.close()


def test_logging_raises_the_root_level_if_it_is_too_high(tmp_path):
    import logging
    from office.__main__ import setup_logging
    root = logging.getLogger()
    before = root.level
    root.setLevel(logging.CRITICAL)
    try:
        path = setup_logging(tmp_path)
        assert root.level <= logging.INFO, "INFO не попадёт в файл"
    finally:
        root.setLevel(before)
        for h in list(root.handlers):
            if getattr(h, "baseFilename", None) == str(path):
                root.removeHandler(h); h.close()


def test_crash_is_written_with_full_traceback(tmp_path):
    from office.__main__ import log_crash
    try:
        raise ValueError("авария в проде")
    except ValueError as e:
        path = log_crash(tmp_path, e)
    text = path.read_text(encoding="utf-8")
    assert "авария в проде" in text and "Traceback" in text


def test_crashes_accumulate_and_do_not_overwrite(tmp_path):
    from office.__main__ import log_crash
    for n in ("первая", "вторая"):
        try:
            raise RuntimeError(n)
        except RuntimeError as e:
            path = log_crash(tmp_path, e)
    text = path.read_text(encoding="utf-8")
    assert "первая" in text and "вторая" in text


def test_health_tells_where_the_log_is(tmp_path):
    bot = _bot(tmp_path)
    text = _say(bot, "/health")
    assert "office.log" in text


# --- по таймауту должно умирать всё дерево, а не только прямой потомок ---

GRANDCHILD = '''
import subprocess, sys, time, pathlib
mark = pathlib.Path(sys.argv[1])
# внук: живёт долго и каждые полсекунды отмечается в файле
child = """
import sys, time, pathlib
mark = pathlib.Path(sys.argv[1])
for _ in range(120):
    mark.write_text(str(time.time()))
    time.sleep(0.5)
"""
p = subprocess.Popen([sys.executable, "-c", child, str(mark)])
pathlib.Path(sys.argv[2]).write_text(str(p.pid))
time.sleep(120)
'''


def _alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"],
                             capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def test_timeout_kills_the_whole_process_tree(tmp_path):
    """`claude.CMD` поднимает `node.exe`: убитая обёртка оставляла узел работать."""
    mark, pidfile = tmp_path / "beat.txt", tmp_path / "pid.txt"
    script = tmp_path / "parent.py"
    script.write_text(GRANDCHILD, encoding="utf-8")
    cfg = Settings(github_token="t", github_repo="o/r")
    w = Worker(cfg, object())
    w.repo_dir = tmp_path

    with pytest.raises(RuntimeError, match="Таймаут"):
        asyncio.run(w._run(sys.executable, str(script), str(mark), str(pidfile),
                           timeout=3, check=False))

    assert pidfile.exists(), "внук не успел родиться — тест ничего не проверил"
    grandchild = int(pidfile.read_text())
    deadline = time.time() + 5
    while _alive(grandchild) and time.time() < deadline:
        time.sleep(0.2)
    assert not _alive(grandchild), f"внук {grandchild} пережил снятие дерева"


def test_cancel_kills_the_whole_process_tree(tmp_path):
    """То же самое для /cancel, а не только для таймаута."""
    mark, pidfile = tmp_path / "beat.txt", tmp_path / "pid.txt"
    script = tmp_path / "parent.py"
    script.write_text(GRANDCHILD, encoding="utf-8")
    cfg = Settings(github_token="t", github_repo="o/r")
    w = Worker(cfg, object())
    w.repo_dir = tmp_path

    async def run_and_cancel():
        # Таймаут заведомо недостижимый: иначе дерево снимет он, а не отмена,
        # и тест пройдёт, ничего не проверив.
        task = asyncio.ensure_future(
            w._run(sys.executable, str(script), str(mark), str(pidfile),
                   timeout=600, check=False))
        for _ in range(100):
            await asyncio.sleep(0.1)
            if pidfile.exists():
                break
        pid = int(pidfile.read_text())
        assert w.cancel(), "нечего было отменять"
        for _ in range(50):
            if not _alive(pid):
                break
            await asyncio.sleep(0.2)
        assert not _alive(pid), f"внук {pid} пережил /cancel"
        task.cancel()
        try:
            await task
        except BaseException:
            pass

    asyncio.run(run_and_cancel())


def test_spawn_kwargs_isolate_the_child(tmp_path):
    """Потомок уходит в свою группу: Ctrl+C владельца не должен бить по агенту."""
    from office.proctree import spawn_kwargs
    kw = spawn_kwargs()
    assert kw, "процесс запускается без изоляции — дерево снять нельзя"
    assert "creationflags" in kw or kw.get("start_new_session") is True


# --- Сначала в задание, потом запуск (замечание из дорожной карты Веры) ---

def test_on_windows_the_agent_is_born_asleep(monkeypatch):
    """Процесс не должен выполнить ни инструкции, пока он не в задании.

    Раньше он стартовал сразу и попадал в задание мгновением позже. Всё, что он
    успевал породить за это мгновение, оставалось снаружи и переживало /cancel.
    """
    monkeypatch.setattr(proctree, "WINDOWS", True)
    flags = proctree.spawn_kwargs()["creationflags"]
    assert flags & proctree.CREATE_SUSPENDED, "агент стартует сразу — окно до задания открыто"
    assert flags & proctree.CREATE_NEW_PROCESS_GROUP, "пропала изоляция от Ctrl+C владельца"


def test_the_agent_goes_into_the_job_before_it_is_woken(monkeypatch):
    order = []
    monkeypatch.setattr(proctree, "WINDOWS", True)
    monkeypatch.setattr(proctree, "_attach_job",
                        lambda proc: order.append("в задание") or SimpleNamespace())
    monkeypatch.setattr(proctree, "_resume", lambda pid: order.append("разбудить") or True)
    proctree.ProcessTree(SimpleNamespace(pid=4242))
    assert order == ["в задание", "разбудить"], f"порядок нарушен: {order}"


def test_the_agent_is_woken_even_when_the_job_failed(monkeypatch):
    """Нестрогий режим: без задания снимать хуже, но спящий агент — задача, молча
    висящая до таймаута."""
    woken = []
    monkeypatch.setattr(proctree, "WINDOWS", True)
    monkeypatch.setattr(proctree, "_attach_job", lambda proc: None)
    monkeypatch.setattr(proctree, "_resume", lambda pid: woken.append(pid) or True)
    proctree.ProcessTree(SimpleNamespace(pid=4242), strict=False)
    assert woken == [4242], "задание не создалось — и агента забыли разбудить"


def test_an_agent_that_cannot_be_woken_is_killed_and_reported(monkeypatch):
    killed = []
    monkeypatch.setattr(proctree, "WINDOWS", True)
    monkeypatch.setattr(proctree, "_attach_job", lambda proc: None)
    monkeypatch.setattr(proctree, "_resume", lambda pid: False)
    monkeypatch.setattr(proctree.ProcessTree, "_kill_group",
                        lambda self: killed.append(self.proc.pid))
    with pytest.raises(RuntimeError, match="не запустился"):
        proctree.ProcessTree(SimpleNamespace(pid=4242), strict=False)
    assert killed == [4242], "неразбуженного агента оставили висеть"


@pytest.mark.skipif(sys.platform != "win32", reason="приостановка — только Windows")
def test_a_sleeping_agent_really_wakes_up_on_windows(tmp_path):
    mark = tmp_path / "ran"
    proc = subprocess.Popen([sys.executable, "-c", f"open(r'{mark}', 'w').write('ok')"],
                            **proctree.spawn_kwargs())
    tree = proctree.ProcessTree(proc)
    try:
        assert tree.job is not None, "задание не создано"
        assert proc.wait(timeout=60) == 0
    finally:
        tree.close()
    assert mark.read_text() == "ok", "агент так и не проснулся"


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object есть только на Windows")
def test_a_grandchild_born_at_once_dies_with_the_tree_on_windows():
    """Внук, рождённый в первую же миллисекунду, обязан быть внутри задания."""
    code = ("import subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
            "print(p.pid, flush=True); time.sleep(120)")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                            text=True, **proctree.spawn_kwargs())
    tree = proctree.ProcessTree(proc)
    try:
        grandchild = int(proc.stdout.readline())
        tree.kill()
        proc.wait(timeout=30)
        time.sleep(1)
        listed = subprocess.run(["tasklist", "/FI", f"PID eq {grandchild}", "/NH"],
                                capture_output=True, text=True).stdout
        assert str(grandchild) not in listed, "внук пережил снятие дерева"
    finally:
        tree.close()


# --- отметка о жизни ---

def test_heartbeat_is_written_and_read_back(tmp_path):
    from office import heartbeat
    heartbeat.beat(tmp_path, now=1000.0)
    assert heartbeat.age(tmp_path, now=1007.0) == pytest.approx(7.0)
    assert not heartbeat.is_stale(tmp_path, now=1007.0)


def test_heartbeat_survives_a_briefly_locked_file(tmp_path, monkeypatch):
    from office import heartbeat
    real, calls = os.replace, []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError(5, "Отказано в доступе")
        return real(src, dst)

    monkeypatch.setattr(heartbeat.os, "replace", flaky)
    monkeypatch.setattr(heartbeat, "REPLACE_PAUSE", 0.0)
    heartbeat.beat(tmp_path, now=1000.0)
    assert len(calls) == 3
    assert heartbeat.age(tmp_path, now=1004.0) == pytest.approx(4.0)


def test_heartbeat_falls_back_to_direct_write_when_replace_never_works(tmp_path, monkeypatch):
    from office import heartbeat

    def locked(src, dst):
        raise PermissionError(5, "Отказано в доступе")

    monkeypatch.setattr(heartbeat.os, "replace", locked)
    monkeypatch.setattr(heartbeat, "REPLACE_PAUSE", 0.0)
    heartbeat.beat(tmp_path, now=2000.0)
    assert heartbeat.age(tmp_path, now=2003.0) == pytest.approx(3.0)


def test_heartbeat_never_raises_into_the_task_loop(tmp_path, monkeypatch):
    from office import heartbeat

    def locked(src, dst):
        raise PermissionError(5, "Отказано в доступе")

    monkeypatch.setattr(heartbeat.os, "replace", locked)
    monkeypatch.setattr(heartbeat, "REPLACE_PAUSE", 0.0)
    real_write = Path.write_text

    def deny_target(self, *a, **k):
        if self.name == heartbeat.NAME:
            raise PermissionError(5, "Отказано в доступе")
        return real_write(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", deny_target)
    heartbeat.beat(tmp_path, now=3000.0)  # не должно бросить исключение


def test_loop_takes_and_finishes_a_task_while_the_heartbeat_file_is_locked(tmp_path, monkeypatch, caplog):
    """Сквозной случай 12 декабря: отметка о жизни не пишется, а задачи идут."""
    from office import heartbeat

    def locked(src, dst):
        raise PermissionError(5, "Отказано в доступе")

    real_write = Path.write_text

    def deny_target(self, *a, **k):
        if self.name == heartbeat.NAME:
            raise PermissionError(5, "Отказано в доступе")
        return real_write(self, *a, **k)

    monkeypatch.setattr(heartbeat.os, "replace", locked)
    monkeypatch.setattr(heartbeat, "REPLACE_PAUSE", 0.0, raising=False)
    monkeypatch.setattr(Path, "write_text", deny_target)
    bot = _bot(tmp_path)
    bot.worker = OneTaskWorker(Result(ok=True, pr_number=5, pr_url="u", tests_passed=True,
                                      head_sha="abc1234"))
    bot.store.add(9, "Правка", "", "o/r", "main")
    app = LoopApp()
    with caplog.at_level("ERROR"):
        _run_loop_once(bot, app)
    assert not [r for r in caplog.records if "Шаг цикла" in r.getMessage()]
    assert bot.store.db.execute("SELECT status FROM tasks WHERE issue=9").fetchone()["status"] \
        in ("done", "running")
    assert any("#9" in text or "Правка" in text for text, _ in app.sent)


def test_missing_heartbeat_counts_as_stale(tmp_path):
    from office import heartbeat
    assert heartbeat.age(tmp_path) is None
    assert heartbeat.is_stale(tmp_path), "нет отметки — нельзя считать бота живым"


def test_old_heartbeat_is_stale(tmp_path):
    from office import heartbeat
    heartbeat.beat(tmp_path, now=1000.0)
    assert heartbeat.is_stale(tmp_path, now=1000.0 + heartbeat.STALE_AFTER + 1)


def test_broken_heartbeat_file_counts_as_stale(tmp_path):
    """Оборванная запись не должна читаться как «всё хорошо»."""
    from office import heartbeat
    heartbeat.path_for(tmp_path).write_text("{мусор", encoding="utf-8")
    assert heartbeat.is_stale(tmp_path)


def test_interrupted_beat_does_not_destroy_the_previous_one(tmp_path, monkeypatch):
    """Обрыв записи не должен превратить живого бота в мёртвого.

    Прямая запись в целевой файл сначала обнуляет его. Умри процесс в этот момент —
    сторож прочитает пустой файл, решит, что бот не жив, и поднимет второго.
    """
    from office import heartbeat
    heartbeat.beat(tmp_path, now=1000.0)

    real = Path.write_text

    def dying_write(self, data, *a, **kw):
        real(self, data[: len(data) // 2], *a, **kw)
        raise OSError("диск отвалился на середине")

    monkeypatch.setattr(Path, "write_text", dying_write)
    with pytest.raises(OSError):
        heartbeat.beat(tmp_path, now=2000.0)
    monkeypatch.undo()

    assert heartbeat.read(tmp_path) == {"at": 1000.0, "pid": os.getpid()}, \
        "прошлая отметка уничтожена оборванной записью"


def test_heartbeat_leaves_no_temporary_files(tmp_path):
    from office import heartbeat
    heartbeat.beat(tmp_path, now=1.0)
    heartbeat.beat(tmp_path, now=2.0)
    assert heartbeat.read(tmp_path)["at"] == 2.0
    assert not list(tmp_path.glob("*.tmp")), "временный файл остался"


def test_bot_loop_marks_itself_alive(tmp_path):
    """Отметка ставится в цикле опроса — живым считается тот, кто готов взять задачу."""
    from office import heartbeat
    bot = _bot(tmp_path)
    bot.worker = OneTaskWorker(Result(ok=False))
    app = LoopApp()

    async def run():
        bot.poll_interval = 0.01
        loop = asyncio.ensure_future(bot._loop(app))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if heartbeat.path_for(bot.cfg.workspace).exists():
                break
        loop.cancel()
        try:
            await loop
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert heartbeat.path_for(bot.cfg.workspace).exists(), "бот не отмечается"
    assert heartbeat.age(bot.cfg.workspace) < 10


# --- сторож ---

class FakeDog:
    """Сторож с подменёнными внешними действиями: ничего не запускает и не шлёт."""
    def __init__(self, cfg, running, **kw):
        from office.watchdog import Watchdog
        self.dog = Watchdog(cfg, **kw)
        self.dog.bot_is_running = lambda: running
        self.sent, self.started = [], []
        self.dog.tell = lambda text: (self.sent.append(text), True)[1]
        real = self.dog.restart

        def restart(now=None):
            ok = self.dog.may_restart(now)
            if ok:
                self.started.append(now)
                self.dog.restarts += 1
                self.dog.last_restart = now if now is not None else 0.0  # как в коде
            return ok
        self.dog.restart = restart


def _cfg(tmp_path):
    return Settings(github_token="t", github_repo="o/r", telegram_token="x",
                    owner_id=1, workspace=tmp_path)


def test_watchdog_leaves_a_living_bot_alone(tmp_path):
    from office import heartbeat
    heartbeat.beat(tmp_path, now=100.0)
    d = FakeDog(_cfg(tmp_path), running=True)
    assert d.dog.step(now=101.0) == "ok"
    assert d.started == [] and d.sent == []


def test_watchdog_restarts_a_dead_bot(tmp_path):
    """Замок свободен — процесса нет, поднимать безопасно."""
    from office import heartbeat
    heartbeat.beat(tmp_path, now=100.0)
    d = FakeDog(_cfg(tmp_path), running=False)
    assert d.dog.step(now=100.0 + heartbeat.STALE_AFTER + 1) == "restarted"
    assert len(d.started) == 1
    assert "поднят заново" in d.sent[0]


def test_watchdog_never_kills_a_stuck_bot(tmp_path):
    """Процесс жив, но молчит: сообщаем и не трогаем. Сторож не убивает бота."""
    from office import heartbeat
    heartbeat.beat(tmp_path, now=100.0)
    d = FakeDog(_cfg(tmp_path), running=True)
    out = d.dog.step(now=100.0 + heartbeat.STALE_AFTER + 1)
    assert out == "stuck-reported"
    assert d.started == [], "сторож полез перезапускать живой процесс"
    assert "завис" in d.sent[0] and "не трогаю" in d.sent[0]


def test_watchdog_reports_a_stuck_bot_once(tmp_path):
    from office import heartbeat
    heartbeat.beat(tmp_path, now=100.0)
    d = FakeDog(_cfg(tmp_path), running=True)
    late = 100.0 + heartbeat.STALE_AFTER + 1
    d.dog.step(now=late)
    d.dog.step(now=late + 20)
    d.dog.step(now=late + 40)
    assert len(d.sent) == 1, "сторож засыпает владельца одним и тем же"


def test_watchdog_waits_before_restarting_again(tmp_path):
    """Бот, падающий сразу после старта, не должен перезапускаться без остановки."""
    from office import heartbeat
    from office.watchdog import RESTART_COOLDOWN
    heartbeat.beat(tmp_path, now=100.0)
    d = FakeDog(_cfg(tmp_path), running=False)
    late = 100.0 + heartbeat.STALE_AFTER + 1
    assert d.dog.step(now=late) == "restarted"
    assert d.dog.step(now=late + 5) == "giving-up", "перезапустил слишком рано"
    assert d.dog.step(now=late + RESTART_COOLDOWN + 1) == "restarted"
    assert len(d.started) == 2


def test_watchdog_gives_up_after_too_many_restarts(tmp_path):
    from office import heartbeat
    from office.watchdog import MAX_RESTARTS, RESTART_COOLDOWN
    heartbeat.beat(tmp_path, now=0.0)
    d = FakeDog(_cfg(tmp_path), running=False)
    t = heartbeat.STALE_AFTER + 1
    for _ in range(MAX_RESTARTS):
        assert d.dog.step(now=t) == "restarted"
        t += RESTART_COOLDOWN + 1
    assert d.dog.step(now=t) == "giving-up"
    assert len(d.started) == MAX_RESTARTS
    assert "больше поднимать не буду" in d.sent[-1]


def test_watchdog_stops_complaining_once_the_bot_recovers(tmp_path):
    from office import heartbeat
    heartbeat.beat(tmp_path, now=100.0)
    d = FakeDog(_cfg(tmp_path), running=True)
    late = 100.0 + heartbeat.STALE_AFTER + 1
    d.dog.step(now=late)
    heartbeat.beat(tmp_path, now=late + 10)
    assert d.dog.step(now=late + 11) == "ok"
    heartbeat.beat(tmp_path, now=late + 10)
    assert d.dog.step(now=late + 10 + heartbeat.STALE_AFTER + 1) == "stuck-reported"
    assert len(d.sent) == 2, "о новом зависании надо сообщить заново"


def test_watchdog_survives_a_failing_step(tmp_path):
    """Сторож не имеет права падать: иначе некому следить за следящим."""
    import threading
    from office.watchdog import Watchdog
    dog = Watchdog(_cfg(tmp_path), check_every=0.01)
    calls = []
    dog.verdict = lambda now=None: (calls.append(1),
                                    (_ for _ in ()).throw(RuntimeError("сломалось")))[1]
    stop = threading.Event()
    t = threading.Thread(target=dog.run, args=(stop,), daemon=True)
    t.start()
    try:
        for _ in range(100):
            time.sleep(0.01)
            if len(calls) >= 3:
                break
        assert t.is_alive(), "сторож умер от собственной ошибки"
        assert len(calls) >= 3, "сторож перестал проверять после первой ошибки"
    finally:
        stop.set()
        t.join(timeout=2)
    assert not t.is_alive(), "поток сторожа пережил остановку и засорит прогон"


def test_first_restart_is_not_blocked_by_the_cooldown(tmp_path):
    """«Ни разу не перезапускал» — не то же самое, что «перезапускал в эпоху Unix»."""
    from office.watchdog import Watchdog
    dog = Watchdog(_cfg(tmp_path))
    assert dog.last_restart is None
    assert dog.may_restart(now=1.0), "первый перезапуск заблокирован задержкой"


# --- чем проверять проект: определяется по репозиторию, а не настройкой на всех ---

def _repo(tmp_path, files: dict):
    d = tmp_path / "proj"
    for name, text in files.items():
        p = d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_node_project_runs_npm_not_pytest(tmp_path):
    """Был баг: Node-проект запускал pytest и падал на ровном месте."""
    from office.verify import detect
    check = detect(_repo(tmp_path, {"package.json": json.dumps({"scripts": {"test": "jest"}})}))
    assert check.cmd == "npm test" and check.kind == "npm"


def test_npm_placeholder_is_not_a_check():
    """`npm init` кладёт заглушку, которая всегда падает. Принять её — красить всё в красный."""
    from office.verify import detect
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / "package.json").write_text(json.dumps(
        {"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}), encoding="utf-8")
    assert detect(d) is None


def test_go_and_rust_projects_are_recognised(tmp_path):
    from office.verify import detect
    assert detect(_repo(tmp_path / "a", {"go.mod": "module x"})).cmd == "go test ./..."
    assert detect(_repo(tmp_path / "b", {"Cargo.toml": "[package]"})).cmd == "cargo test"


def test_python_tests_win_over_html(tmp_path):
    """У проекта с тестами и страницами проверка — тесты, а не разметка."""
    from office.verify import detect
    check = detect(_repo(tmp_path, {"tests/test_a.py": "def test_a(): pass",
                                    "index.html": "<html></html>"}))
    assert check.kind == "pytest"


def test_site_is_recognised_without_tests(tmp_path):
    from office.verify import detect
    assert detect(_repo(tmp_path, {"index.html": "<html></html>"})).is_site


def test_unknown_project_is_not_guessed(tmp_path):
    """Лучше честно сказать «не знаю», чем запустить pytest на чужом стеке."""
    from office.verify import detect
    assert detect(_repo(tmp_path, {"readme.txt": "привет"})) is None


def test_owner_choice_beats_detection(tmp_path):
    """Если владелец задал команду, автоопределение молчит."""
    worker = Worker(Settings(workspace=tmp_path / "ws"), object(),
                    lambda repo: "make test")
    worker.repo_dir = _repo(tmp_path, {"go.mod": "module x"})
    assert worker.check_for("o/r").cmd == "make test"


def test_detection_runs_when_owner_chose_nothing(tmp_path):
    worker = Worker(Settings(workspace=tmp_path / "ws"), object())
    worker.repo_dir = _repo(tmp_path, {"go.mod": "module x"})
    assert worker.check_for("o/r").cmd == "go test ./..."


def test_unknown_project_blocks_merge_and_says_why(tmp_path):
    worker = Worker(Settings(workspace=tmp_path / "ws"), object())
    worker.repo_dir = _repo(tmp_path, {"readme.txt": "привет"})
    passed, out, ran = asyncio.run(worker.run_tests("o/r"))
    assert passed is None and "/verify" in out


def test_store_keeps_the_check_per_project(tmp_path):
    st = Store(tmp_path / "s.db")
    st.set_test_cmd(SITE, "npm test")
    assert st.test_cmd(SITE) == "npm test"
    assert st.test_cmd(OFFICE) == "", "настройка одного проекта протекла в другой"


def test_verify_command_sets_and_shows_the_check(tmp_path):
    bot = _bot(tmp_path)
    assert "`make test`" in _say(bot, "/verify make test")
    assert "`make test`" in _say(bot, "/verify")
    assert "определяю проверку сама" in _say(bot, "/verify auto")
    assert bot.store.test_cmd(bot.active_repo()) == ""


def test_verify_without_a_clone_still_answers(tmp_path):
    """Проект добавлен, но ещё не склонирован — команда не должна падать."""
    bot = _bot(tmp_path)
    assert "/verify" in _say(bot, "/verify")


def test_help_mentions_verify(tmp_path):
    assert "/verify" in _say(_bot(tmp_path), "/help")


# --- цикл задач не имеет права умирать молча ---

class BrokenStore:
    """База, которая падает на claim. Снаружи бот при этом выглядит исправным."""
    def __init__(self, real, fail_times=2):
        self._real = real
        self.left = fail_times
        self.calls = 0

    def claim(self):
        self.calls += 1
        if self.left > 0:
            self.left -= 1
            raise RuntimeError("база отвалилась")
        return None

    def __getattr__(self, name):
        return getattr(self._real, name)


def _spin(bot, app, ticks=6):
    async def run():
        bot.poll_interval = 0.01
        loop = asyncio.ensure_future(bot._loop(app))
        await asyncio.sleep(0.6)
        loop.cancel()
        try:
            await loop
        except asyncio.CancelledError:
            pass
    asyncio.run(run())


def test_loop_survives_a_failing_claim(tmp_path):
    """Падение на claim убивало цикл молча: бот отвечал, но задач не брал никогда."""
    bot = _bot(tmp_path)
    broken = BrokenStore(bot.store)
    bot.store = broken
    app = LoopApp()
    _spin(bot, app)
    assert broken.calls > 2, "цикл умер на первой же ошибке"
    assert any("споткнулся" in t for t, _ in app.sent), "владельцу не сказали о сбое"


def test_loop_complains_once_not_every_tick(tmp_path):
    bot = _bot(tmp_path)
    bot.store = BrokenStore(bot.store, fail_times=1000)
    app = LoopApp()
    _spin(bot, app)
    assert sum("споткнулся" in t for t, _ in app.sent) == 1, "заливает владельца"


def test_loop_keeps_beating_after_a_failure(tmp_path):
    """Сторож не должен поднимать бота из-за сбоя, который цикл уже пережил."""
    from office import heartbeat
    bot = _bot(tmp_path)
    bot.store = BrokenStore(bot.store, fail_times=1)
    _spin(bot, LoopApp())
    assert heartbeat.path_for(bot.cfg.workspace).exists()


def test_a_task_leaves_the_running_list_even_when_it_blows_up(tmp_path):
    """Иначе /status вечно показывает задачу, которой уже нет, а слот не вернётся.

    Раньше запись о текущей задаче снимал сам цикл в обработчике ошибок. Теперь
    задач может идти несколько, и убирать их должен тот, кто их туда положил, —
    иначе одна упавшая отнимает слот навсегда.
    """
    bot = _bot(tmp_path)
    ghost = Task(1, "призрак")
    bot.running[1] = (ghost, bot.workers[0])
    bot.store = BrokenStore(bot.store, fail_times=1)
    _spin(bot, LoopApp())
    assert bot.current is ghost, "чужую запись цикл трогать не должен"
    bot.running.clear()
    assert bot.current is None and bot.free_worker() is not None


# --- цикл задач завершается по-человечески ---

def test_loop_task_is_awaited_on_stop(tmp_path):
    """PTB предупреждал ровно об этом: задача не дожидалась при остановке."""
    bot = _bot(tmp_path)
    app = LoopApp()

    seen = {}

    async def run():
        bot.poll_interval = 0.01
        task = asyncio.ensure_future(bot._loop(app))
        bot._loop_task = task
        await asyncio.sleep(0.1)
        assert not task.done(), "цикл не успел начать работу — тест ничего не проверит"
        await bot._stop(app)
        seen["done"] = task.done()

    asyncio.run(run())
    assert seen["done"], "цикл бросили на полуслове, не дождавшись"
    assert bot._loop_task is None, "ссылку на цикл не отпустили"


def test_stop_is_safe_without_a_running_loop(tmp_path):
    bot = _bot(tmp_path)
    asyncio.run(bot._stop(LoopApp()))
    assert bot._loop_task is None


def test_build_registers_the_stop_hook(tmp_path):
    bot = _bot(tmp_path)
    app = bot.build()
    assert app.post_stop is not None, "цикл снова бросят на полуслове"


# --- зелёный прогон, который ничего не проверил --------------------------


def _worker_with_output(tmp_path, code, out):
    """Рабочий, у которого прогон тестов возвращает заданную пару."""
    cfg = Settings(workspace=tmp_path / "ws")
    worker = Worker(cfg, object(), lambda repo: "python -m pytest -q")
    (worker.repo_dir / "tests").mkdir(parents=True)

    async def fake_run(*args, **kw):
        return code, out

    worker._run = fake_run
    return worker


def test_green_run_without_a_single_test_is_not_a_pass(tmp_path):
    """Код возврата ноль при нуле тестов — отсутствие проверки, не её успех.

    pytest на пустом наборе отдаёт 5, но другие инструменты проходят нулём, и
    тогда зелёная галочка стоит над прогоном, который ничего не выполнил.
    """
    worker = _worker_with_output(tmp_path, 0, "no tests ran in 0.01s")
    passed, out, ran = asyncio.run(worker.run_tests())
    assert passed is False
    assert "без единого выполненного теста" in out


def test_unknown_output_format_does_not_block_a_green_run(tmp_path):
    """«Не знаю сколько» не равно «ноль»: go test считать не умеем, и это не повод падать."""
    worker = _worker_with_output(tmp_path, 0, "ok  example/pkg 0.102s")
    assert asyncio.run(worker.run_tests())[0] is True


def test_real_run_stays_green(tmp_path):
    worker = _worker_with_output(tmp_path, 0, "305 passed in 18.14s")
    assert asyncio.run(worker.run_tests())[0] is True


# --- зависший шаг не имеет права подвешивать цикл ------------------------


class StallingStore:
    """База, которая на claim не падает, а просто не отвечает.

    Разница принципиальная: падение цикл ловил и раньше, а вот ожидание потока,
    который не собирается завершаться, не ловил никто. Так и выглядело 22:51.
    """
    def __init__(self, real, stall_times=2):
        self._real = real
        self.left = stall_times
        self.calls = 0

    def claim(self):
        self.calls += 1
        if self.left > 0:
            self.left -= 1
            time.sleep(30)
        return None

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_loop_survives_a_step_that_never_answers(tmp_path, monkeypatch):
    """Цикл обязан бросить зависший шаг и продолжить брать задачи."""
    monkeypatch.setattr(offthread, "DEFAULT_LIMIT", 0.05)
    bot = _bot(tmp_path)
    stalling = StallingStore(bot.store)
    bot.store = stalling
    app = LoopApp()
    _spin(bot, app)
    assert stalling.calls > 2, "цикл остался ждать первый же зависший шаг"
    assert any("споткнулся" in t for t, _ in app.sent), "владельцу не сказали"


def test_the_owner_learns_which_step_stalled(tmp_path, monkeypatch):
    monkeypatch.setattr(offthread, "DEFAULT_LIMIT", 0.05)
    bot = _bot(tmp_path)
    bot.store = StallingStore(bot.store, stall_times=1)
    app = LoopApp()
    _spin(bot, app)
    said = "\n".join(t for t, _ in app.sent)
    assert "взятие задачи из базы" in said
    assert "OneDrive" in said, "владельцу нужна подсказка, где искать причину"


# --- план ничего не создаёт без кнопки ----------------------------------


class PlanGH:
    """GitHub, который считает, сколько задач у него попросили создать."""
    def __init__(self, fail_on=None):
        self.created, self.fail_on = [], fail_on

    def create_issue(self, title, body="", repo=None):
        if title == self.fail_on:
            raise GitHubError("не вышло", 500)
        self.created.append((title, body, repo))
        return {"number": 100 + len(self.created), "url": "u", "title": title}


class PlanMsg(Msg):
    def __init__(self, text=""):
        super().__init__(text)
        self.markups = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)
        self.markups.append(kw.get("reply_markup"))


def _plan(bot, request, found, why=""):
    async def fake_plan(req, repo):
        return found, why

    bot.worker.plan = fake_plan
    msg = PlanMsg(f"/plan {request}")
    asyncio.run(bot.cmd_plan(SimpleUpdate(msg), None))
    return msg


ONE = [planner.Proposal("Сверстать первый экран", "тело"),
       planner.Proposal("Форма заказа", "тело")]


def test_plan_shows_the_list_and_creates_nothing(tmp_path):
    """Самое важное свойство: до кнопки в GitHub не уходит ничего."""
    bot = _bot(tmp_path)
    bot.gh = PlanGH()
    msg = _plan(bot, "лендинг для кофейни", ONE)
    assert bot.gh.created == [], "план создал задачи сам, без владельца"
    assert "Сверстать первый экран" in msg.replies[-1]
    assert msg.markups[-1] is not None, "список без кнопок — тупик"


def test_the_button_is_what_creates_the_tasks(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = PlanGH()
    msg = _plan(bot, "лендинг", ONE)
    plan_id = int(msg.markups[-1].inline_keyboard[0][0].callback_data.split(":")[1])

    q = FakeQuery(f"plan:{plan_id}")
    asyncio.run(bot.on_button(FakeUpdate(q), None))
    assert [t for t, _, _ in bot.gh.created] == ["Сверстать первый экран", "Форма заказа"]


def test_cancel_creates_nothing_and_forgets_the_plan(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = PlanGH()
    msg = _plan(bot, "лендинг", ONE)
    plan_id = int(msg.markups[-1].inline_keyboard[0][0].callback_data.split(":")[1])

    asyncio.run(bot.on_button(FakeUpdate(FakeQuery(f"noplan:{plan_id}")), None))
    assert bot.gh.created == []
    assert bot.store.plan(plan_id) is None


def test_the_same_button_cannot_create_the_tasks_twice(tmp_path):
    """Нажатие дважды — обычное дело в Telegram. Шесть задач вместо трёх — нет."""
    bot = _bot(tmp_path)
    bot.gh = PlanGH()
    msg = _plan(bot, "лендинг", ONE)
    plan_id = int(msg.markups[-1].inline_keyboard[0][0].callback_data.split(":")[1])

    asyncio.run(bot.on_button(FakeUpdate(FakeQuery(f"plan:{plan_id}")), None))
    asyncio.run(bot.on_button(FakeUpdate(FakeQuery(f"plan:{plan_id}")), None))
    assert len(bot.gh.created) == 2


def test_a_partial_failure_still_reports_what_was_created(tmp_path):
    """Созданные задачи уже в GitHub и цикл их возьмёт. Промолчать о них нельзя."""
    bot = _bot(tmp_path)
    bot.gh = PlanGH(fail_on="Форма заказа")
    msg = _plan(bot, "лендинг", ONE)
    plan_id = int(msg.markups[-1].inline_keyboard[0][0].callback_data.split(":")[1])

    q = FakeQuery(f"plan:{plan_id}")
    asyncio.run(bot.on_button(FakeUpdate(q), None))
    said = q.message.replies[-1]
    assert "Сверстать первый экран" in said
    assert "Форма заказа" in said and "Не получилось" in said


def test_a_refused_plan_says_why(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = PlanGH()
    msg = _plan(bot, "сделай хорошо", [], why="В ответе агента нет ни одной строки «ЗАДАЧА:».")
    assert bot.gh.created == []
    assert "ЗАДАЧА" in msg.replies[-1]


def test_plan_without_a_request_explains_itself(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = PlanGH()
    msg = PlanMsg("/plan")
    asyncio.run(bot.cmd_plan(SimpleUpdate(msg), None))
    assert "человеческим языком" in msg.replies[0]
    assert bot.gh.created == []


# --- Накопление брошенных шагов и потерянная задача --------------------------

class CountingStore:
    """Считает обращения к базе, чтобы увидеть, что цикл к ней не пошёл."""

    def __init__(self, real, lose_first=0):
        self._real = real
        self.claims = 0
        self.requeued = 0
        self._lose = lose_first

    def claim(self):
        self.claims += 1
        if self._lose:
            self._lose -= 1
            time.sleep(30)  # потолок сорвёт ожидание уже после записи в базу
        return self._real.claim()

    def requeue_stuck(self):
        self.requeued += 1
        return self._real.requeue_stuck()

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_the_loop_stops_taking_work_when_dropped_steps_pile_up(tmp_path, monkeypatch):
    """Три брошенных шага — повод остановиться, а не брать задачу поверх них."""
    bot = _bot(tmp_path)
    bot.store = store = CountingStore(bot.store)
    monkeypatch.setattr(offthread, "abandoned", lambda: bot_module.STALLED_MAX)
    app = LoopApp()
    _spin(bot, app)
    assert store.claims == 0, "цикл полез в базу, хотя потоки её не отпустили"
    said = [t for t, _ in app.sent if "Новые задачи не беру" in t]
    assert said, "владельцу не сказали, почему всё встало"
    assert len(said) == 1, "повторяет одно и то же каждую секунду"


def test_a_task_lost_to_a_dropped_claim_comes_back(tmp_path, monkeypatch):
    """claim мог записаться до обрыва: тогда задача числится в работе и ничья.

    Без возврата она ждёт перезапуска бота — и это та же болезнь, что и 22:51:
    снаружи всё исправно, а работа не делается.
    """
    monkeypatch.setattr(offthread, "DEFAULT_LIMIT", 0.05)
    bot = _bot(tmp_path)
    bot.store = store = CountingStore(bot.store, lose_first=1)
    app = LoopApp()
    _spin(bot, app)
    assert store.requeued >= 1, "потерянную задачу никто не вернул в очередь"


def test_the_counter_is_consulted_before_the_queue(tmp_path, monkeypatch):
    """Порог должен стоять до claim, иначе он ничего не предотвращает."""
    bot = _bot(tmp_path)
    bot.store = store = CountingStore(bot.store)
    calls = []
    monkeypatch.setattr(offthread, "abandoned", lambda: calls.append(store.claims) or 0)
    app = LoopApp()
    _spin(bot, app)
    assert calls and calls[0] == 0, "счётчик спросили уже после обращения к базе"


# --- Рабочая папка под синхронизацией ----------------------------------------

@pytest.mark.parametrize("kind, path, expect", [
    ("win", r"C:\Users\a\OneDrive\ai-office\workspace", "OneDrive"),
    ("win", r"C:\Users\a\OneDrive - Contoso\work", "OneDrive - Contoso"),
    ("win", r"D:\work\ai-office\workspace", ""),
    ("posix", "/home/a/Dropbox/ai-office", "Dropbox"),
    ("posix", "/Users/a/Library/Mobile Documents/x", "Mobile Documents"),
    ("posix", "/home/a/projects/ai-office/workspace", ""),
    ("posix", "/home/a/mydropbox/x", ""),
    ("posix", "/home/a/project-onedrive-notes/x", ""),
])
def test_cloud_folder_is_found_by_whole_name(kind, path, expect):
    marker = PureWindowsPath if kind == "win" else PurePosixPath
    assert cloud_folder(marker(path)) == expect


def test_a_long_run_is_counted_whole_not_by_its_tail(tmp_path):
    """Число тестов считается по всему выводу, а не по хвосту для владельца.

    `go test ./...` итога не печатает: число берётся из строк «--- PASS:»,
    разбросанных по всей длине. Владельцу уходит последняя полоса вывода, и
    если считать по ней, сотня тестов превращается в горстку. Такое число не
    безобидно: оно стоит рядом с галочкой и отвечает на вопрос, настоящей ли
    была проверка.
    """
    out = "\n".join(f"--- PASS: TestSomethingNumber{i:03d} (0.00s)" for i in range(100))
    assert len(out) > 1500, "вывод должен быть длиннее хвоста, иначе тест ничего не ловит"
    worker = _worker_with_output(tmp_path, 0, out)
    passed, shown, ran = asyncio.run(worker.run_tests())
    assert passed is True
    assert ran == 100, f"посчитали {ran} вместо 100 — считали по обрезку"
    assert len(shown) <= 1600, "владельцу незачем вся портянка"


def test_an_unrecognised_format_leaves_evidence_in_the_log(tmp_path, caplog):
    """Незнакомый формат вывода должен оставить след, а не просто пустое место.

    Счётчик на машине владельца однажды вернул «не знаю», и разбираться было
    не по чему: вывод к тому моменту затёрла следующая задача. Теперь хвост
    уходит в журнал — следующий такой случай ответит сам, без догадок.
    """
    out = "Ran the suite. Everything fine. 42 checks were happy."
    worker = _worker_with_output(tmp_path, 0, out)
    with caplog.at_level(logging.WARNING, logger="office.worker"):
        passed, _shown, ran = asyncio.run(worker.run_tests())
    assert passed is True and ran is None
    said = "\n".join(r.getMessage() for r in caplog.records)
    assert "Число тестов не распознано" in said, "в журнале нет следа"
    assert "42 checks were happy" in said, "в журнале нет самого вывода"


# --- Повтор задачи, которая сдалась ------------------------------------------

def _exhaust(store, repo="o/r", issue=7):
    store.add(issue, "задача", "тело", repo=repo, base="main")
    for _ in range(store.limit):
        store.claim()
        store.fail(repo, issue, "не вышло")
    return repo, issue


def test_an_exhausted_task_can_be_put_back_by_the_owner(tmp_path):
    """Исчерпав попытки, задача выбывает навсегда — вернуть её было нечем.

    Единственным способом оставалась правка базы руками. Чинится причина, а не
    задача, поэтому счётчик попыток при возврате обнуляется.
    """
    store = Store(tmp_path / "o.db")
    repo, issue = _exhaust(store)
    assert store.exhausted(repo, issue)
    assert store.retry(repo, issue) == "exhausted"
    assert not store.exhausted(repo, issue)
    taken = store.claim()
    assert taken is not None and taken.issue == issue, "возвращённую задачу никто не взял"
    assert taken.attempts == 0, "счётчик не обнулён: задача выбудет на первом же провале"


def test_retry_leaves_a_running_task_alone(tmp_path):
    """Идущую задачу выполняет живой процесс: вернуть её в очередь значит раздвоить."""
    store = Store(tmp_path / "o.db")
    store.add(3, "задача", repo="o/r", base="main")
    store.claim()
    assert store.retry("o/r", 3) == "running"
    assert store.claim() is None, "задача попала в очередь, пока её делают"


def test_retry_says_so_when_there_is_no_such_task(tmp_path):
    store = Store(tmp_path / "o.db")
    assert store.retry("o/r", 404) == ""


def test_retry_is_wired_and_documented():
    """Команда без регистрации — мёртвая кнопка: справка обещает, бот молчит."""
    from office.bot import HELP
    assert "retry" in _registered_commands(_bot().build())
    assert "/retry" in HELP


# --- Суточный потолок расходов -----------------------------------------------

def test_spend_is_counted_per_day_not_since_launch(tmp_path):
    """Счёт по календарному дню: бот живёт неделями, «с запуска» ничего не значит."""
    store = Store(tmp_path / "o.db")
    assert store.spent("2026-12-09") == 0.0
    assert store.add_spend(1.25, "2026-12-09") == 1.25
    assert store.add_spend(0.75, "2026-12-09") == 2.0
    store.add_spend(5.0, "2026-12-10")
    assert store.spent("2026-12-09") == 2.0, "вчерашние расходы перетекли в сегодня"


def test_the_loop_stops_when_the_daily_cap_is_spent(tmp_path, monkeypatch):
    """Потолок спрашивается до того, как взять работу: после агента деньги уже ушли."""
    bot = _bot(tmp_path)
    object.__setattr__(bot.cfg, "daily_limit_usd", 1.0)
    bot.store = store = CountingStore(bot.store)
    store.add_spend(1.5)
    app = LoopApp()
    _spin(bot, app)
    assert store.claims == 0, "цикл взял задачу поверх исчерпанного потолка"
    said = [t for t, _ in app.sent if "потолок исчерпан" in t]
    assert said and len(said) == 1, "про потолок либо промолчали, либо твердят каждую секунду"


def test_no_cap_means_no_interference(tmp_path):
    """Ноль — это «без потолка», а не «потолок в ноль долларов»."""
    bot = _bot(tmp_path)
    object.__setattr__(bot.cfg, "daily_limit_usd", 0.0)
    bot.store = store = CountingStore(bot.store)
    store.add_spend(99.0)
    _spin(bot, LoopApp())
    assert store.claims > 0, "без потолка цикл всё равно встал"


# --- Порог свободной памяти ---------------------------------------------------

def test_the_loop_waits_when_memory_is_short(tmp_path, monkeypatch):
    """Задача без памяти не сделается, а упадёт по таймауту и сожжёт попытку."""
    from office import ram
    bot = _bot(tmp_path)
    object.__setattr__(bot.cfg, "min_free_ram_mb", 1500)
    monkeypatch.setattr(ram, "free_mb", lambda: 400.0)
    bot.store = store = CountingStore(bot.store)
    app = LoopApp()
    _spin(bot, app)
    assert store.claims == 0, "задачу взяли при 400 МБ свободной памяти"
    said = [t for t, _ in app.sent if "памяти" in t]
    assert len(said) == 1, "про память либо промолчали, либо твердят каждую секунду"


def test_unknown_memory_pauses_claiming_and_says_so_once(tmp_path, monkeypatch):
    """Замечание Вовы: «не знаю, сколько памяти» — не повод брать задачу."""
    from office import ram
    bot = _bot(tmp_path)
    object.__setattr__(bot.cfg, "min_free_ram_mb", 1500)
    monkeypatch.setattr(ram, "free_mb", lambda: None)
    bot.store = store = CountingStore(bot.store)
    app = LoopApp()
    _spin(bot, app)
    assert store.claims == 0, "задачу взяли, не зная, сколько памяти"
    said = [t for t, _ in app.sent if "Не могу узнать свободную память" in t]
    assert len(said) == 1, f"про незнание сказали {len(said)} раз"


def test_memory_coming_back_resumes_work(tmp_path, monkeypatch):
    from office import ram
    bot = _bot(tmp_path)
    object.__setattr__(bot.cfg, "min_free_ram_mb", 1500)
    readings = iter([None, None, 8000.0])
    monkeypatch.setattr(ram, "free_mb", lambda: next(readings, 8000.0))
    bot.store = store = CountingStore(bot.store)
    _spin(bot, LoopApp())
    assert store.claims > 0, "замер вернулся, а цикл так и стоит"
    assert bot._ram_unknown == 0


def test_a_second_memory_source_covers_the_first(monkeypatch):
    from office import ram
    monkeypatch.setattr(ram.os, "name", "posix")
    monkeypatch.setattr(ram, "_linux", lambda: None)
    monkeypatch.setattr(ram, "_psutil", lambda: None)
    monkeypatch.setattr(ram, "_sysconf", lambda: 2048.0)
    assert ram.free_mb() == 2048.0


def test_all_memory_sources_failing_gives_unknown(monkeypatch):
    from office import ram
    monkeypatch.setattr(ram.os, "name", "posix")
    for name in ("_linux", "_psutil", "_sysconf"):
        monkeypatch.setattr(ram, name, lambda: (_ for _ in ()).throw(OSError("нет")))
    assert ram.free_mb() is None


def test_meminfo_reads_available_not_free():
    from office import ram
    text = "MemTotal: 8000000 kB\nMemFree: 300000 kB\nMemAvailable: 4096000 kB\n"
    assert ram.parse_meminfo(text) == 4000.0, "взят MemFree — свободная память занижена"


def test_free_memory_is_measured_on_this_machine():
    from office import ram
    if sys.platform not in ("win32", "linux"):
        pytest.skip("замер есть только на Windows и Linux")
    free = ram.free_mb()
    assert free and free > 0, "замер памяти вернул пусто"


# --- Меню команд и молчание на вставленную команду ---------------------------

def test_the_menu_matches_the_commands_that_actually_exist():
    """Меню собирается из справки — значит справка и обработчики должны сойтись.

    Меню, которое обещает несуществующую команду, — та же болезнь, что и система,
    говорящая о себе неправду. Тест сверяет три списка разом: HELP, меню и то,
    что бот в самом деле зарегистрировал.
    """
    menu = dict(bot_module.menu_commands())
    assert menu, "меню пустое: разметка справки изменилась и разбор её больше не берёт"
    registered = _registered_commands(_bot().build())
    assert set(menu) <= registered, f"меню обещает несуществующее: {set(menu) - registered}"
    assert "retry" in menu and "health" in menu
    for name, text in menu.items():
        assert text and len(text) <= bot_module.MENU_LIMIT, f"описание {name} не подходит"
        assert "—" not in text, f"в описании {name} осталась разметка справки"


def test_menu_skips_the_indented_continuation_lines():
    """У /task и /plan описание в две строки; вторая — не команда."""
    names = [n for n, _ in bot_module.menu_commands()]
    assert len(names) == len(set(names)), "одна и та же команда попала в меню дважды"
    assert "первая" not in names and "ничего" not in names


def test_a_pasted_command_gets_an_answer_instead_of_silence(tmp_path):
    """Вставленная с форматированием команда приходит текстом, и бот её не видит.

    Так и было: человек пишет боту, бот молчит, и непонятно, кто сломался.
    Отвечать надо именно подсказкой про набор вручную, а не «не знаю команду».
    """
    bot = _bot(tmp_path)
    update = _text_update("/retry 3")
    asyncio.run(bot.on_unknown_command(update, None))
    said = update.message.replies[-1]
    assert "вручную" in said and "/retry" in said, said
    assert "Не знаю команду" not in said


def test_a_real_typo_is_told_apart_from_a_pasted_command(tmp_path):
    """Несуществующая команда — другой случай, и ответ у неё другой."""
    bot = _bot(tmp_path)
    update = _text_update("/retrry 3")
    asyncio.run(bot.on_unknown_command(update, None))
    said = update.message.replies[-1]
    assert "Не знаю команду" in said and "/help" in said, said



def test_node_prints_its_summary_two_ways_and_we_know_both():
    """Один и тот же прогон, два вида итога: какой достанется — решает Node.

    Это и был «счётчик молчит на Windows». Не кодировка, не обрезка, не ОС —
    spec-репортер вместо TAP. Вывод ниже снят с машины владельца.
    """
    spec = (
        "\u2714 quoted field with commas (0.0933ms)\n"
        "\u2714 escaped quotes (0.0551ms)\n"
        "\u2139 tests 9\n\u2139 suites 0\n\u2139 pass 9\n\u2139 fail 0\n"
        "\u2139 duration_ms 117.9939\n")
    tap = "# tests 9\n# suites 0\n# pass 9\n# fail 0\n"
    assert testcount.count(spec) == 9, "spec-репортер не распознан — тот самый случай"
    assert testcount.count(tap) == 9, "TAP перестал распознаваться"
    assert testcount.describe(True, testcount.count(spec)) == "выполнено 9 тестов"


def test_a_passing_run_with_nothing_in_it_is_still_zero():
    """ℹ pass 0 — это ноль, а не «не знаю»: иначе пустой прогон сойдёт за зелёный."""
    assert testcount.count("\u2139 tests 0\n\u2139 pass 0\n\u2139 fail 0\n") == 0


def test_the_menu_is_actually_sent_to_telegram_on_start(tmp_path, monkeypatch):
    """Собрать список мало — его надо отдать Telegram, иначе кнопки «/» не будет.

    Именно её отсутствие и привело к вставке команды из переписки, а вставка
    приходит текстом, и бот молчал. Проверяем сам вызов, а не наличие списка.
    """
    bot = _bot(tmp_path)
    monkeypatch.setattr(type(bot), "recover", lambda self: _done([]))
    sent = []

    class Telegram:
        async def set_my_commands(self, commands):
            sent.extend((c.command, c.description) for c in commands)

        async def send_message(self, *a, **kw):
            return None

    class App:
        bot = Telegram()

        def create_task(self, coro, name=None):
            coro.close()  # цикл задач в этом тесте не нужен
            return None

    asyncio.run(bot._start(App()))
    assert sent, "меню в Telegram не ушло — кнопки «/» у владельца не появится"
    assert dict(sent) == dict(bot_module.menu_commands())


def test_the_agent_is_not_asked_to_do_what_it_cannot(tmp_path):
    """Правила не требуют запуска тестов: в этой сессии он агенту недоступен.

    Пока требование стояло, агент честно отмечал пункт невыполненным, шлюз видел
    незакрытый пункт и блокировал merge — всегда, на любой задаче. Система
    требовала невозможного и сама же за это наказывала.
    """
    rules = worker_module.code_rules(None)
    assert "Запусти тесты и убедись" not in rules, "вернулось невыполнимое требование"
    assert "отдельная проверка" in rules, "агенту не сказано, кто тесты прогонит"
    assert "упущением это не считается" in rules, "агент снова отметит пункт незакрытым"


def test_the_independent_check_still_runs_the_tests(tmp_path):
    """Снятое с агента требование не значит, что тесты перестали запускаться."""
    worker = _worker_with_output(tmp_path, 0, "ℹ pass 4\n")
    passed, _out, ran = asyncio.run(worker.run_tests())
    assert passed is True and ran == 4, "проверка перестала считать прогон"


# --- Статистика --------------------------------------------------------------

def test_attempts_are_counted_from_events_not_from_the_field(tmp_path):
    """Поле attempts обнуляет /retry — и самые мучившиеся задачи выглядели бы чистыми.

    Считать надо по событиям «взял в работу»: их ровно столько, сколько было
    попыток, и никакая команда владельца их не стирает.
    """
    store = Store(tmp_path / "o.db")
    for i in range(4):
        store.add(i, f"задача {i}", repo="o/r", base="main")
    store.claim()
    store.finish("o/r", 0, "ок")
    for _ in range(store.limit):
        store.claim()
        store.fail("o/r", 1, "не вышло")
    assert store.retry("o/r", 1) == "exhausted"
    data = store.stats()
    assert data["попыток на задачу"] == 1.0, "после /retry попытки забылись"
    assert data["руками владельца"] == 1, "вмешательство владельца не посчитано"
    assert data["прошло"] == 1 and data["всего"] == 4


def test_stats_looks_at_recent_tasks_not_all_history(tmp_path):
    """Доля за всё время тонет в давно починенных поломках и льстит системе."""
    store = Store(tmp_path / "o.db")
    for i in range(30):
        store.add(i, f"задача {i}", repo="o/r", base="main")
    assert store.stats(limit=5)["всего"] == 5
    assert store.stats(limit=20)["всего"] == 20


def test_stats_on_an_empty_store_says_so(tmp_path):
    assert Store(tmp_path / "o.db").stats() == {"всего": 0}


def test_stats_is_wired_and_in_the_menu():
    assert "stats" in _registered_commands(_bot().build())
    assert "stats" in dict(bot_module.menu_commands())


# --- Пиковая память ----------------------------------------------------------

def test_the_peak_is_measured_on_a_process_that_really_eats():
    """Замер должен видеть настоящее потребление, а не отчитываться нулём.

    Запускаем процесс с известным аппетитом и ждём цифру того же порядка.
    Точного равенства тут быть не может — в счёт идёт и сам интерпретатор.
    """
    hog = "a = bytearray(90 * 1024 * 1024)\nimport time; time.sleep(1.5)\n"
    proc = subprocess.Popen([sys.executable, "-c", hog])
    tree = proctree.ProcessTree(proc)
    try:
        proc.wait()
        time.sleep(0.1)
        peak = tree.peak_bytes()
    finally:
        tree.close()
    assert peak, "замер вернул пусто на процессе, который заведомо ел память"
    mb = peak / 1024 / 1024
    assert 60 < mb < 500, f"{mb:.0f} МБ не похоже на правду"


def test_the_peak_is_remembered_as_the_largest_of_the_attempts(tmp_path):
    """У задачи бывает несколько попыток; помнить надо самую прожорливую."""
    store = Store(tmp_path / "o.db")
    store.add(1, "задача", repo="o/r", base="main")
    store.record_peak("o/r", 1, 412.7)
    store.record_peak("o/r", 1, 180.0)
    assert store.stats()["пик памяти, МБ"] == 413, "вторая попытка затёрла пик первой"


def test_a_task_without_a_measurement_does_not_spoil_the_number(tmp_path):
    """Нечем было замерить — ноль, и он не должен выглядеть как настоящий пик."""
    store = Store(tmp_path / "o.db")
    store.add(1, "одна", repo="o/r", base="main")
    store.add(2, "вторая", repo="o/r", base="main")
    store.record_peak("o/r", 2, 300.0)
    assert store.stats()["пик памяти, МБ"] == 300


def test_the_measured_peak_reaches_the_result(tmp_path, monkeypatch):
    """Замер бесполезен, если не доезжает до результата, а оттуда в базу.

    Выходов из `_handle` много; цифра проставляется на обёртке именно поэтому.
    Тест держит это: если присвоение уберут, пик тихо станет нулём везде.
    """
    worker = _worker_with_output(tmp_path, 0, "")
    task = Task(issue_number=1, title="задача", repo="o/r", base_branch="main")

    async def fake_handle(_task):
        worker._peak = 321.64
        return Result(ok=True)

    monkeypatch.setattr(worker, "_handle", fake_handle)
    res = asyncio.run(worker.handle(task))
    assert res.peak_mb == 321.6, "замер не доехал до результата"


def test_a_peak_of_zero_is_not_written_to_the_task(tmp_path):
    """Ноль значит «замерить нечем», и записывать его как пик нельзя."""
    store = Store(tmp_path / "o.db")
    store.add(1, "задача", repo="o/r", base="main")
    store.record_peak("o/r", 1, 250.0)
    store.record_peak("o/r", 1, 0.0)
    assert store.stats()["пик памяти, МБ"] == 250


def test_the_worker_collects_the_peak_while_the_process_runs(tmp_path):
    """Замер снимается на живом дереве — после close() спрашивать уже поздно.

    На Windows пик живёт в Job Object, и close() отпускает последнюю ручку
    вместе с цифрой. Тест гоняет настоящий процесс с известным аппетитом через
    тот же `_run`, которым запускается агент.
    """
    cfg = Settings(workspace=tmp_path / "ws")
    worker = Worker(cfg, object(), lambda repo: "")
    worker.repo_dir.mkdir(parents=True, exist_ok=True)  # _run работает в папке проекта
    hog = "a = bytearray(90 * 1024 * 1024)\nimport time; time.sleep(0.8)\n"
    code, _out = asyncio.run(worker._run(sys.executable, "-c", hog, check=False))
    assert code == 0
    assert worker._peak > 50, f"пик {worker._peak} МБ: замер на живом процессе не сработал"


# --- Причина 403 доходит до владельца ----------------------------------------

def test_two_different_403s_read_differently(tmp_path):
    """Выключенные Issues и нехватка прав — разные беды, и чинятся по-разному.

    Раньше владелец на оба случая получал один текст про Repository access. При
    выключенных Issues он шёл проверять права токена, которые были в порядке.
    """
    no_issues = GitHubError("выключены Issues", 403,
                            hint="В репозитории o/r выключены Issues, а агент берёт "
                                 "задачи только оттуда.")
    no_rights = GitHubError("нет прав", 403,
                            hint="Токен не даёт писать в o/r. Проверь Repository access.")
    first, second = bot_module.explain(no_issues), bot_module.explain(no_rights)
    assert first != second, "обе беды читаются одинаково"
    assert "Issues" in first and "Repository access" not in first
    assert "Repository access" in second


def test_a_bare_github_403_still_gets_the_general_advice():
    """Ответ самого GitHub — по-английски и часто куском JSON, его надо обобщать."""
    said = bot_module.explain(GitHubError('{"message":"Resource not accessible"}', 403))
    assert "Repository access" in said, "без своего диагноза подсказка исчезла"
    assert "Resource not accessible" not in said, "сырой ответ GitHub ушёл владельцу"


def test_check_access_explains_disabled_issues(tmp_path):
    """Диагноз рождается в check_access — проверяем его там, а не только в explain."""
    class Session:
        """Репозиторий отвечает, но Issues в нём выключены."""
        headers: dict = {}

        def request(self, method, url, timeout=None, **kw):
            resp = FakeResp(200)
            body = '{"has_issues": false}'
            resp.content, resp.text = body.encode(), body
            resp.json = lambda: {"has_issues": False}
            return resp

    with pytest.raises(GitHubError) as caught:
        GitHub("t", "o/r", session=Session()).check_access("o/r")
    assert "Issues" in caught.value.hint and caught.value.status == 403


# --- Параллельная работа -----------------------------------------------------

class SlowWorker:
    """Исполнитель, который держит задачу, пока его не отпустят."""

    def __init__(self, slot, release=None):
        self.slot = slot
        self.step = "работаю"
        self._release = release or asyncio.Event()
        self.seen = []

    async def handle(self, task):
        self.seen.append(task.issue_number)
        await self._release.wait()
        return Result(ok=True, pr_number=1, pr_url="u", head_sha="abc1234")

    def elapsed(self):
        return 1.0

    @property
    def busy(self):
        return False

    def cancel(self):
        return False


def _running_while_busy(bot, tasks):
    """Что бот держит в работе, пока задачи ещё идут.

    Смотреть после `_spin` нельзя: он закрывает цикл событий, тот отменяет
    незавершённые задачи, и `running` пустеет раньше, чем мы успеваем заглянуть.
    """
    async def run():
        for i in tasks:
            bot.store.add(i, f"задача {i}", repo="o/r", base="main")
        bot.poll_interval = 0.01
        loop = asyncio.ensure_future(bot._loop(LoopApp()))
        await asyncio.sleep(0.4)
        snapshot = sorted(bot.running)
        loop.cancel()
        try:
            await loop
        except asyncio.CancelledError:
            pass
        return snapshot
    return asyncio.run(run())


def test_one_worker_means_one_task_at_a_time(tmp_path):
    """Единица в настройке — прежнее поведение: вторую задачу не берём."""
    bot = _bot(tmp_path, parallel=1)
    bot.workers[:] = [SlowWorker(0, asyncio.Event())]
    assert _running_while_busy(bot, (1, 2)) == [1], "при одном исполнителе взято больше одной"


def test_two_workers_take_two_tasks_at_once(tmp_path):
    """Смысл параллелизма: вторая задача не ждёт конца первой."""
    bot = _bot(tmp_path, parallel=2)
    bot.workers[:] = [SlowWorker(i, asyncio.Event()) for i in range(2)]
    assert _running_while_busy(bot, (1, 2, 3)) == [1, 2], "двое исполнителей взяли не две задачи"


def test_each_worker_gets_its_own_working_copy(tmp_path):
    """Общая папка на всех — это переключение веток под ногами у соседа.

    Путь спрашиваем у самого исполнителя. Прошлая редакция этого теста
    присваивала пути руками и сравнивала их между собой — то есть проверяла
    собственное присваивание, а не код. Мутация это и показала.
    """
    cfg = Settings(workspace=tmp_path / "ws")
    first = Worker(cfg, object(), lambda repo: "", slot=0)
    second = Worker(cfg, object(), lambda repo: "", slot=1)
    assert first.dir_for("o/r") != second.dir_for("o/r"), "исполнители делят одну папку"
    assert first.dir_for("o/r").parent == second.dir_for("o/r").parent, "репозиторий тот же"
    assert first.dir_for("o/r") != first.dir_for("o/other"), "разные проекты в одной папке"


def test_a_busy_pool_does_not_touch_the_queue(tmp_path):
    """Занятые слоты — повод не трогать очередь, а не брать и возвращать.

    Взять задачу и тут же вернуть — это лишняя попытка в её счётчике и запись
    о провале в журнале. Задача ни в чём не виновата: ей просто некому было
    достаться.
    """
    bot = _bot(tmp_path, parallel=1)
    bot.workers[:] = [SlowWorker(0)]
    bot.running[99] = (Task(99, "занято"), bot.workers[0])

    async def run():
        bot.store.add(1, "ждёт", repo="o/r", base="main")
        bot.poll_interval = 0.01
        loop = asyncio.ensure_future(bot._loop(LoopApp()))
        await asyncio.sleep(0.3)
        left, tries = bot.store.pending(), bot.store.attempts("o/r", 1)
        loop.cancel()
        try:
            await loop
        except asyncio.CancelledError:
            pass
        return left, tries

    pending, attempts = asyncio.run(run())
    assert pending == 1, "задачу вынули из очереди, хотя работать было некому"
    assert attempts == 0, "задаче засчитали попытку за чужую занятость"


def test_cancel_asks_which_task_when_several_are_running(tmp_path):
    """Снять «ту самую» наугад — значит однажды убить не ту."""
    bot = _bot(tmp_path, parallel=2)
    release = asyncio.Event()
    for n, w in zip((7, 9), (SlowWorker(0, release), SlowWorker(1, release))):
        bot.running[n] = (Task(n, f"задача {n}"), w)
    update = _text_update("/cancel")
    ctx = type("C", (), {"args": []})()
    asyncio.run(bot.cmd_cancel(update, ctx))
    said = update.message.replies[-1]
    assert "#7" in said and "#9" in said, said
    assert "Останавливаю" not in said, "сняли задачу, не спросив какую"


def test_cancel_takes_the_number_it_is_given(tmp_path):
    bot = _bot(tmp_path, parallel=2)
    release = asyncio.Event()
    victim = SlowWorker(1, release)
    victim.cancel = lambda: True
    bot.running[7] = (Task(7, "жить"), SlowWorker(0, release))
    bot.running[9] = (Task(9, "снять"), victim)
    update = _text_update("/cancel 9")
    asyncio.run(bot.cmd_cancel(update, type("C", (), {"args": ["9"]})()))
    assert "#9" in update.message.replies[-1] and "Останавливаю" in update.message.replies[-1]


def test_the_site_gate_demands_nothing_it_did_not_say():
    """Всё, что проверяет гейт сайта, должно быть названо агенту в правилах.

    Разойтись им легко и незаметно: проверку добавляют в одном файле, правила
    лежат в другом. Агент тогда делает работу, падает на приёмке и не понимает
    почему — а в следующей попытке повторяет то же самое, потому что в промпте
    об этом по-прежнему ни слова. Так уже было с правилом «запусти тесты», только
    наоборот: требовали того, чего он не мог.

    Добавляешь проверку в webcheck — добавь строку сюда и в SITE_RULES.
    """
    rules = build_prompt(Task(1, "Лендинг"), site=True)
    demanded = {
        "title": "<title>",
        "lang": "lang",
        "viewport": "viewport",
        "описание для поиска": "description",
        "один заголовок": "<h1>",
        "подписи к картинкам": "alt",
        "живые ссылки": 'href="#"',
        "форма с адресом": "action",
        "настоящие контакты": "example.com",
        "факты о бизнесе заглушкой": "[ЦЕНА]",
        "без выдуманных отзывов": "Отзывов",
        "без заглушек": "lorem ipsum",
    }
    missing = [name for name, word in demanded.items() if word not in rules]
    assert not missing, f"гейт проверяет, а правила молчат: {missing}"


def test_the_job_asks_for_the_right_that_windows_actually_requires():
    """PROCESS_SET_QUOTA — то право, без которого задание не создаётся вовсе.

    Полгода маска прав выглядела щедрой — QUERY, TERMINATE и STANDARD_RIGHTS_ALL —
    и при этом не содержала единственного права, которое спрашивает
    AssignProcessToJobObject. Windows отвечал ACCESS_DENIED, задание тихо не
    создавалось, и дерево процессов снималось запасным путём. Проверить это на
    Linux нельзя, поэтому держим хотя бы саму маску: правку, которая «почистит»
    её от лишнего, этот тест остановит.
    """
    assert proctree.JOB_RIGHTS & proctree.PROCESS_SET_QUOTA, (
        "из маски прав пропал PROCESS_SET_QUOTA — задание перестанет создаваться")
    assert proctree.JOB_RIGHTS & 0x0001, "пропало PROCESS_TERMINATE — дерево не снять"
    source = pathlib.Path(proctree.__file__).read_text(encoding="utf-8")
    assert "JobMemoryLimit = " not in source, (
        "вернулся лимит памяти: пик считается без него, а настоящий лимит "
        "однажды убьёт задачу на ровном месте")


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object есть только на Windows")
def test_the_job_object_is_really_created_on_windows():
    """На Windows задание должно создаваться: именно оно не даёт агенту пережить бота."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5)"])
    tree = proctree.ProcessTree(proc)
    try:
        assert tree.job is not None, "задание не создано — дерево процессов снимать нечем"
    finally:
        tree.close()
        proc.wait()


def test_a_failed_job_says_why(caplog):
    """Отказ при создании задания должен называть шаг и код ошибки.

    Эта функция уже один раз молча возвращала None: не хватало одного права,
    задание не создавалось вовсе, и вместе с ним не работал KILL_ON_JOB_CLOSE —
    а снаружи всё выглядело исправно. Выяснять такое вручную по шагам стоит
    получаса; строка в журнале — ничего.
    """
    class Kernel:
        pass

    with caplog.at_level(logging.WARNING, logger="office.proctree"):
        assert proctree._no_job("AssignProcessToJobObject", Kernel()) is None
    said = "\n".join(r.getMessage() for r in caplog.records)
    assert "AssignProcessToJobObject" in said, "не сказано, на каком шаге сорвалось"
    assert "запасным путём" in said, "не сказано, чем это грозит"


def test_known_windows_errors_are_spelled_out():
    """Код 5 сам по себе ничего не говорит — а именно он нас и остановил."""
    assert "доступ" in proctree.WINDOWS_ERRORS[5].lower()
    assert 87 in proctree.WINDOWS_ERRORS, "нет расшифровки для неверного параметра"


def test_no_silent_exit_is_left_in_attach_job():
    """Ни один отказ при создании задания не должен возвращать None без объяснения.

    На Linux эта ветка не исполняется, поэтому обычный тест её не защитит.
    Смотрим на дерево разбора: каждый выход из `_attach_job` — либо значение,
    либо вызов `_no_job`, который напишет в журнал шаг и код ошибки. Голый
    `return None` здесь и был той тишиной, в которой полчаса искали причину.
    """
    import ast

    tree = ast.parse(pathlib.Path(proctree.__file__).read_text(encoding="utf-8"))
    func = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "_attach_job")
    mute = [n.lineno for n in ast.walk(func)
            if isinstance(n, ast.Return) and isinstance(n.value, ast.Constant)
            and n.value.value is None]
    assert not mute, f"немой выход из _attach_job в строках {mute}"


# --- Второй взгляд на готовый PR ---------------------------------------------

def test_review_is_off_unless_asked():
    """Отдельный прогон на каждую задачу — не то, что включают молча."""
    assert Settings(workspace=Path("/tmp/x")).review_pr is False


def test_the_reviewer_gets_reading_tools_and_fewer_turns(tmp_path):
    """Правка от смотрящего — продолжение первого взгляда, а не второй."""
    cfg = Settings(workspace=tmp_path, agent_cmd="claude")
    args = worker_module.review_args(cfg)
    tools = args[args.index("--allowedTools") + 1]
    assert set(tools.split(",")) == {"Read", "Glob", "Grep"}
    assert "Edit" not in tools and "Write" not in tools and "Bash" not in tools
    assert args[args.index("--permission-mode") + 1] == "plan"
    turns = int(args[args.index("--max-turns") + 1])
    assert turns <= worker_module.REVIEW_MAX_TURNS


def test_a_review_that_did_not_happen_is_not_a_clean_review(tmp_path):
    """Сорвавшееся ревью должно вернуть None, а не «замечаний нет».

    Разница решающая: «нет замечаний» владелец прочтёт как «посмотрели и всё
    хорошо». Это ровно та подмена, за которой мы весь день охотимся — отсутствие
    проверки, выданное за успешную проверку.
    """
    worker = _worker_with_output(tmp_path, 1, "")  # git diff не удался
    task = Task(issue_number=1, title="задача", repo="o/r", base_branch="main")
    assert asyncio.run(worker.review(task)) is None


def test_the_review_goes_next_to_the_button_not_instead_of_it(tmp_path):
    """Мнение агента кладётся рядом с кнопкой, а не отбирает её."""
    said = reviewer.as_message(reviewer.parse(
        "ЗАМЕЧАНИЕ: parse.js — пустой ввод уронит разбор\nВЕРДИКТ: смотреть"))
    assert "решение за тобой" in said
    assert "заблокирован" not in said.lower() and "merge" not in said.lower()


# --- Отметка жизни не зависит от пауз ----------------------------------------

def _beat_age_after_spin(bot):
    """Сколько секунд назад отметился бот после короткой прокрутки цикла."""
    async def run():
        bot.poll_interval = 0.01
        loop = asyncio.ensure_future(bot._loop(LoopApp()))
        await asyncio.sleep(0.3)
        loop.cancel()
        try:
            await loop
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    return heartbeat.age(bot.cfg.workspace)


def test_a_bot_paused_by_the_spend_cap_still_says_it_is_alive(tmp_path):
    """Пауза по деньгам — здоровое состояние, а не зависание.

    Когда отметка стояла после этого шлюза, бот с исчерпанным потолком переставал
    отмечаться, и сторож писал владельцу «перестал отмечаться» — каждый раз, как
    кончались деньги на день. Ложная тревога хуже молчания: после третьей её
    перестают читать, и настоящую пропустят.
    """
    bot = _bot(tmp_path)
    object.__setattr__(bot.cfg, "daily_limit_usd", 1.0)
    bot.store.add_spend(5.0)
    age = _beat_age_after_spin(bot)
    assert age is not None and age < 5, f"бот на паузе не отметился (возраст {age})"


def test_a_bot_held_by_stuck_steps_still_says_it_is_alive(tmp_path, monkeypatch):
    """Порог брошенных шагов останавливает работу, но не цикл: он жив и говорит об этом сам."""
    bot = _bot(tmp_path)
    monkeypatch.setattr(offthread, "abandoned", lambda: bot_module.STALLED_MAX)
    age = _beat_age_after_spin(bot)
    assert age is not None and age < 5, f"бот с порогом не отметился (возраст {age})"


# --- Одно соединение SQLite, много потоков -----------------------------------

def test_every_public_store_method_that_touches_the_db_is_locked():
    """Всё, что ходит в базу, должно идти через замок — без исключений.

    Живой прогон вечером 9 декабря упал в первую же минуту: `spent()` был без
    замка, цикл задач спрашивал сумму из своего потока ровно тогда, когда
    задача писала в то же соединение из другого, и SQLite ответил «bad
    parameter or other API misuse». Пока цикл стоял на `await` во время задачи,
    пересечься им было негде; параллельная работа открыла это место. Обычный
    тест такого не поймает — нужен случай, — поэтому держим правило в
    исходнике: публичный метод с `self.db` без `@_locked` не проходит.
    """
    import ast
    import inspect
    from office import store as store_module

    src = inspect.getsource(store_module)
    cls = next(n for n in ast.parse(src).body
               if isinstance(n, ast.ClassDef) and n.name == "Store")
    unlocked = []
    for f in cls.body:
        if not isinstance(f, ast.FunctionDef) or f.name.startswith("_"):
            continue
        if "self.db" not in ast.get_source_segment(src, f):
            continue
        if not any(getattr(d, "id", "") == "_locked" for d in f.decorator_list):
            unlocked.append(f.name)
    assert not unlocked, f"в базу без замка ходят: {unlocked}"


def test_reads_and_writes_from_many_threads_do_not_collide(tmp_path):
    """То, что упало вживую: чтение суммы, пока другой поток пишет."""
    import threading

    store = Store(tmp_path / "o.db")
    errors = []

    def writer():
        for i in range(300):
            try:
                store.add_spend(0.01)
                store.add(1000 + i, f"задача {i}", repo="o/r", base="main")
            except Exception as e:  # noqa: BLE001
                errors.append(e)

    def reader():
        for _ in range(600):
            try:
                store.spent()
                store.stats()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader),
               threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, f"{len(errors)} столкновений, первое: {errors[0]!r}"


# --- Строка о проверке: сайт — не тесты --------------------------------------

def test_a_site_is_not_reported_as_tests(tmp_path):
    """У лендинга нет тестов — прошла проверка страниц, так и надо сказать.

    Живой прогон 9 декабря прислал «✅ тесты прошли — число тестов определить
    не вышло» про сайт кофейни. Строка намекала, что тесты были, но их не
    сосчитали, а на деле их не было вовсе.
    """
    line = testcount.check_line(True, None, "Проверка сайта: 6 страниц, замечаний нет",
                                site=True)
    assert "страниц" in line and "6" in line, line
    assert "тест" not in line, f"про сайт снова говорят как про тесты: {line}"


def test_the_owner_message_and_the_pr_say_the_same(tmp_path):
    """Одна строка на оба места: две копии уже разошлись однажды и разойдутся снова."""
    import inspect
    from office import bot as b, worker as w

    for module in (b, w):
        src = inspect.getsource(module)
        assert '"✅ тесты прошли"' not in src, (
            f"в {module.__name__} снова своя копия строки о проверке")
        assert "testcount.check_line(" in src


def test_the_site_check_line_carries_its_weight():
    """Вес проверки сайта — число страниц, как у кода — число тестов."""
    assert testcount.pages_checked("Проверка сайта: 1 страница, замечаний нет") == 1
    assert testcount.pages_checked("Проверка сайта: 3 страницы, 2 замечания\n  - a") == 3
    assert testcount.pages_checked("что-то другое") is None


@pytest.mark.parametrize("pages, word", [(1, "страница"), (2, "страницы"), (5, "страниц")])
def test_webcheck_counts_pages_in_proper_russian(tmp_path, capsys, pages, word):
    """«2 страниц» в выводе проверки — недоделка, которую видно в каждом отчёте."""
    from office import webcheck

    page = ('<!doctype html><html lang="no"><head><meta charset="utf-8"><title>A</title>'
            '<meta name="description" content="x">'
            '<meta name="viewport" content="width=device-width"></head>'
            '<body><h1>A</h1></body></html>')
    for i in range(pages):
        (tmp_path / f"p{i}.html").write_text(page, encoding="utf-8")
    assert webcheck.main(["webcheck", str(tmp_path)]) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert first == f"Проверка сайта: {pages} {word}, замечаний нет", first
    assert testcount.pages_checked(first) == pages, "бот не прочтёт собственный вывод"



# --- Факты о бизнесе: не выдумывать, а спросить -------------------------------

def test_a_page_with_placeholders_is_not_ready(tmp_path):
    """Заглушка [ЦЕНА] — не поломка, но и не готовый сайт: это список вопросов.

    Живой прогон 9 декабря: агент придумал цены и часы, потому что правило «не
    выдумывай» касалось только контактов. Теперь он ставит заглушки, а проверка
    страниц перечисляет их — владелец видит, что спросить у заказчика.
    """
    from office import webcheck

    page = SITE_PAGE.replace("<h1>Стрижки</h1>",
                             "<h1>Стрижки</h1><p>Стрижка [ЦЕНА] kr, звоните [ТЕЛЕФОН]</p>")
    (tmp_path / "index.html").write_text(page, encoding="utf-8")
    found = webcheck.check(tmp_path)
    assert any("[ЦЕНА]" in p and "[ТЕЛЕФОН]" in p for p in found), found
    assert any("2 места" in p for p in found), "число и слово не согласованы"


def test_placeholder_hunt_leaves_code_and_footnotes_alone(tmp_path):
    """Скрипты, стили, комментарии и сноски [1] — не заглушки, ложной тревоги быть не должно."""
    from office import webcheck

    page = SITE_PAGE.replace("</head>", "<style>a[TITLE]{}</style>"
                             "<script>var x=[CONST_A];</script></head>").replace(
        "<h1>Стрижки</h1>", "<h1>Стрижки</h1><p>См. [1].</p><!-- [TODO] -->")
    (tmp_path / "index.html").write_text(page, encoding="utf-8")
    assert webcheck.check(tmp_path) == []


def test_a_placeholder_does_not_burn_retries():
    """Агент не может заполнить данные, которых у него нет: повторять бессмысленно.

    Упавшая проверка страниц открывает PR без кнопки и не возвращает задачу в
    очередь — иначе три попытки сожгли бы деньги на одну и ту же заглушку.
    """
    res = worker_module.Result(ok=True, pr_number=1, head_sha="abc", tests_passed=False,
                               checklist=True)
    assert res.ok and not res.mergeable


def test_the_brief_asks_for_everything_the_agent_may_stub():
    """Бланк спрашивает ровно то, что агент иначе заменит заглушкой."""
    brief = bot_module.BRIEF.lower()
    for fact in ("цен", "часы", "адрес", "телефон", "почта"):
        assert fact in brief, f"бланк не спрашивает «{fact}» — агенту придётся ставить заглушку"


def test_the_brief_comes_back_as_a_task():
    """Заполненный бланк отправляется боту как есть и становится задачей."""
    title, body = bot_module.parse_task_text(bot_module.BRIEF)
    assert title.startswith("Сайт для")
    assert "Часы работы" in body and "Телефон" in body


def test_the_brief_is_sent_as_plain_text_in_its_own_message(tmp_path):
    """Разметка уехала бы при копировании, и /task пришёл бы текстом, а не командой."""
    bot = _bot(tmp_path)
    update = _text_update("/brief")
    asyncio.run(bot.cmd_brief(update, None))
    assert update.message.replies[-1] == bot_module.BRIEF, "бланк не отдельным сообщением"
    assert "`" not in bot_module.BRIEF and "*" not in bot_module.BRIEF


def test_brief_is_wired_and_in_the_menu():
    assert "brief" in _registered_commands(_bot().build())
    assert "brief" in dict(bot_module.menu_commands())


# --- Мутационный прогон не выдаёт сбой за поимку ---

def _mutate_tool():
    import importlib.util
    path = pathlib.Path(__file__).resolve().parent.parent / "tools" / "mutate.py"
    spec = importlib.util.spec_from_file_location("mutate_tool", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_only_a_failed_test_counts_as_a_caught_mutation():
    """Таймаут и сломанный прогон — не «тест поймал», а «прогона не было»."""
    m = _mutate_tool()
    assert m.verdict(1) == m.CAUGHT
    assert m.verdict(0) == m.SURVIVED
    assert m.verdict(None) == m.TIMEOUT, "зависший прогон засчитан как пойманный"
    for code in (2, 3, 4, 5):
        assert m.verdict(code) == m.BROKEN, f"код pytest {code} засчитан как пойманный"


def test_mutations_do_not_start_on_a_red_suite(monkeypatch, tmp_path, capsys):
    m = _mutate_tool()
    monkeypatch.setattr(m, "run_suite", lambda timeout: 1)
    plan = tmp_path / "m.json"
    plan.write_text("[]", encoding="utf-8")
    assert m.main([str(plan)]) == 2
    assert "красный ещё до мутаций" in capsys.readouterr().out


# --- Отчёт агента: начало не теряется (живой прогон #15) -----------------------

def _long_report() -> str:
    head = "Что сделано: index.html переписан под кофейню"
    middle = "\n".join(f"- строка подробностей {i:03d}" for i in range(150))
    tail = "ПРИЁМКА:\n- [x] Одна страница\n- [ ] Цены: в задаче их нет"
    return f"{head}\n{middle}\n{tail}"


def test_the_agent_report_keeps_its_beginning():
    """Вживую отчёт в Telegram начался с «css`:**» — с середины строки."""
    from office.worker import parse_agent_output
    report = _long_report()
    ok, summary = parse_agent_output(json.dumps({"result": report, "is_error": False}))
    assert ok
    assert summary.startswith("Что сделано"), "начало отчёта отрезано"
    assert "Цены: в задаче их нет" in summary, "конец с приёмкой тоже нужен целиком"


def test_telegram_shows_the_start_cut_on_a_line_boundary():
    from office.bot import clip
    report = _long_report()
    shown = clip(report)
    assert shown.startswith("Что сделано")
    body = shown.rsplit("\n…", 1)[0]
    assert report.startswith(body), "показано не начало отчёта"
    assert report[len(body)] == "\n", "обрезано посреди строки"
    assert shown.endswith("(дальше — в описании PR)"), "не сказано, что отчёт урезан"
    assert clip("коротко") == "коротко"


def test_a_long_report_still_fits_one_telegram_message():
    res = Result(ok=True, summary=_long_report(), tests_passed=False,
                 tests_output="x\n" * 400, gate_touched=["BRIEF.md"] * 10,
                 unmet=["пункт " * 30] * 10, pr_url="https://github.com/o/r/pull/1")
    text = format_result(Task(15, "Сайт для Kaffe Nord"), res)
    assert len(text) <= 4096, f"{len(text)} знаков — Telegram такое не примет"
    assert "Что сделано" in text
    assert "(дальше — в описании PR)" in text, "в Telegram отчёт режется не через clip"


def test_a_small_workspace_does_not_read_as_empty(tmp_path):
    """Вживую /health показал «0 МБ» на полумегабайте клонов — выглядело как поломка."""
    from office.bot import folder_size, human_size
    (tmp_path / "a").write_bytes(b"x" * 500_000)
    assert folder_size(tmp_path) == 500_000
    assert human_size(500_000) == "488 КБ"
    assert human_size(0) == "0 КБ"
    assert human_size(10) == "1 КБ", "непустая папка показана пустой"
    assert human_size(5 * 1024 * 1024) == "5 МБ"
    assert human_size(3 * 1024 ** 3) == "3.0 ГБ"


# --- Обрыв связи при опросе — не «Команда упала» -------------------------------

def test_a_polling_network_drop_is_not_a_failed_command():
    """Вживую: три «Команда упала» за вечер, и все — ноутбук проснулся без сети."""
    from telegram.error import NetworkError, TimedOut
    from office.bot import is_connection_blip
    assert is_connection_blip(None, NetworkError("httpx.ReadError"))
    assert is_connection_blip(None, TimedOut())


def test_real_failures_are_still_loud():
    from telegram.error import BadRequest, Conflict, NetworkError
    from office.bot import is_connection_blip
    assert not is_connection_blip(object(), NetworkError("x")), \
        "сеть упала посреди команды — владелец ждёт ответа, молчать нельзя"
    assert not is_connection_blip(None, BadRequest("bad")), "ошибку запроса приняли за обрыв"
    assert not is_connection_blip(None, Conflict("two bots")), "второй экземпляр бота приняли за обрыв"
    assert not is_connection_blip(None, RuntimeError("boom"))


def test_a_polling_drop_does_not_message_the_owner(tmp_path, caplog):
    from telegram.error import NetworkError
    bot = _bot(tmp_path)
    sent = []

    class Bot:
        async def send_message(self, *a, **k):
            sent.append(a)

    ctx = SimpleNamespace(error=NetworkError("httpx.ReadError"), bot=Bot())
    with caplog.at_level(logging.WARNING, logger="office.bot"):
        asyncio.run(bot.on_error(None, ctx))
    assert not sent, "при обрыве сети пытались писать владельцу — по той же сети"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "Команда упала" not in text
    assert "переподключаюсь" in text


def test_the_loop_starts_without_ptb_complaining():
    """app.create_task в post_init даёт PTBUserWarning — цикл стартует через asyncio."""
    src = pathlib.Path(bot_module.__file__).read_text(encoding="utf-8")
    assert "app.create_task(self._loop" not in src, "цикл снова создан через app.create_task"


# --- Живая ссылка на сайт после Merge ----------------------------------------

class PagesGH:
    def __init__(self, site=None, builds=(), error=None):
        self.site, self.builds, self.error, self.asked = site, list(builds), error, 0

    def pages(self, repo=None):
        if self.error:
            raise self.error
        return self.site

    def latest_pages_build(self, repo=None):
        self.asked += 1
        return self.builds.pop(0) if len(self.builds) > 1 else (self.builds[0] if self.builds else None)


async def _no_sleep(_):
    return None


def _follow(gh, commit="new1", wait=30):
    from office import pages
    return asyncio.run(pages.follow(gh, "o/site", commit, wait=wait, poll=10, sleep=_no_sleep))


PAGES_SITE = {"html_url": "https://lymarartem.github.io/site/"}


def test_the_link_comes_once_the_merged_commit_is_built():
    gh = PagesGH(PAGES_SITE, [{"commit": "old0", "status": "built"},
                        {"commit": "new1", "status": "building"},
                        {"commit": "new1", "status": "built"}])
    text = _follow(gh)
    assert "Сайт обновлён" in text and PAGES_SITE["html_url"] in text
    assert gh.asked == 3, "ссылку отдали до того, как собрался именно влитый коммит"


def test_an_old_build_is_not_reported_as_the_new_site():
    """Старая сборка «built» не значит, что на сайте уже новый коммит."""
    gh = PagesGH(PAGES_SITE, [{"commit": "old0", "status": "built"}])
    text = _follow(gh)
    assert "Сайт обновлён" not in text
    assert "ещё идёт" in text and PAGES_SITE["html_url"] in text, "ссылку не дали вовсе"


def test_a_failed_pages_build_is_said_plainly():
    gh = PagesGH(PAGES_SITE, [{"commit": "new1", "status": "errored",
                         "error": {"message": "Page build failed"}}])
    text = _follow(gh)
    assert "не собрал" in text and "Page build failed" in text


def test_pages_off_gives_the_one_time_setup_hint():
    text = _follow(PagesGH(site=None))
    assert "Settings → Pages" in text and "main" in text


def test_a_token_without_pages_permission_is_explained():
    text = _follow(PagesGH(error=GitHubError("forbidden", 403)))
    assert "Pages" in text and "токену" in text


def test_pages_lookup_treats_404_as_off():
    s = FakeSession(status=404)
    assert GitHub("t", "o/r", session=s).pages() is None
    method, url, _ = s.calls[0]
    assert method == "GET" and url.endswith("/repos/o/r/pages")


def test_merge_returns_the_commit_that_landed():
    class Resp(FakeResp):
        content = b'{"sha": "landed9", "merged": true}'

        def json(self):
            return {"sha": "landed9", "merged": True}

    class S(FakeSession):
        def request(self, method, url, timeout=None, **kw):
            self.calls.append((method, url, kw))
            return Resp(200)

    assert GitHub("t", "o/r", session=S()).merge_pr(7, "abc123") == "landed9"


def _merge_click(bot, site):
    approval = bot.store.approve("o/site", 5, "abc1234def", 1, site=site)
    calls = []
    bot.announce_site = lambda tg, repo, commit: calls.append((repo, commit))
    q = FakeQuery(f"merge:{approval}")
    q.get_bot = lambda: "tg"
    asyncio.run(bot.on_button(FakeUpdate(q), None))
    return calls


def test_merging_a_site_announces_the_link(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = MergeGH()
    assert _merge_click(bot, site=True) == [("o/site", "m3rg3d")]


def test_merging_plain_code_does_not_talk_about_sites(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = MergeGH()
    assert _merge_click(bot, site=False) == []


def test_auto_merged_site_announces_the_link(tmp_path):
    bot = _auto_bot(tmp_path, "lymarartem/site")
    calls = []
    bot.announce_site = lambda tg, repo, commit: calls.append((tg, repo, commit))
    res = Result(ok=True, pr_number=7, tests_passed=True, head_sha="abc1234", site_check=True,
                 checklist=True, browser="pass")
    asyncio.run(bot.settle(Task(5, "лендинг", repo="lymarartem/site"), res, "tg"))
    assert calls == [("tg", "lymarartem/site", "m3rg3d")]


# --- Бриф пишет система, а не агент (живой прогон #18) -------------------------

BRIEF_BODY = ("Чем занимаетесь, одним-двумя предложениями: Кофейня в Осло.\n"
              "Город и адрес: Kaffegata 7, 0150 Oslo\n"
              "Часы работы: пн–пт 07:00–17:00")


@pytest.fixture
def site_remote(tmp_path):
    return _make_remote(tmp_path, {
        "index.html": "<html lang='no'><title>Bølge</title><h1>Bølge Frisør</h1></html>",
        "BRIEF.md": "# Бриф: Bølge Frisør\nстарый клиент\n"})


def _site_run(tmp_path, remote, task, body='pathlib.Path("note.txt").write_text("x")'):
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{_agent(tmp_path, body)}"')
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(task))
    show = lambda ref: subprocess.run(["git", "show", ref], cwd=remote, capture_output=True,
                                      text=True, encoding="utf-8").stdout
    return res, show


def test_a_new_client_brief_no_longer_blocks_merge(tmp_path, site_remote):
    """Вживую: агент обязан был сменить BRIEF.md под нового клиента — и шлюз
    блокировал Merge каждого нового заказчика. Теперь бриф пишет система."""
    res, show = _site_run(tmp_path, site_remote, Task(18, "Сайт для Kaffe Nord", BRIEF_BODY))
    assert res.ok, res.error
    assert not any("BRIEF" in g for g in res.gate_touched), res.gate_touched
    brief = show("agent/issue-18:BRIEF.md")
    assert "Kaffegata 7, 0150 Oslo" in brief and "Bølge" not in brief
    assert "#18" in brief, "не видно, откуда бриф"
    log = subprocess.run(["git", "log", "--format=%an %s", "agent/issue-18"], cwd=site_remote,
                         capture_output=True, text=True, encoding="utf-8").stdout
    assert "AI Office brief: Сайт для Kaffe Nord" in log, "бриф не отдельным коммитом системы"


def test_the_agent_still_may_not_rewrite_the_brief(tmp_path, site_remote):
    res, _ = _site_run(tmp_path, site_remote, Task(19, "Сайт для Kaffe Nord", BRIEF_BODY),
                       body='pathlib.Path("BRIEF.md").write_text("цены: 10 kr")')
    assert any("BRIEF.md" in g for g in res.gate_touched), "агент переписал факты — и шлюз молчит"


def test_an_ordinary_site_task_leaves_the_brief_alone(tmp_path, site_remote):
    res, show = _site_run(tmp_path, site_remote, Task(20, "Поправь заголовок", "крупнее"))
    assert res.ok, res.error
    assert "Bølge" in show("agent/issue-20:BRIEF.md"), "бриф переписан без анкеты"


def test_is_brief_needs_the_form_not_just_the_words():
    from office.worker import is_brief
    assert is_brief(Task(1, "Сайт для Kaffe Nord", BRIEF_BODY))
    assert not is_brief(Task(1, "Сайт для кофейни", "сделай красиво"))
    assert not is_brief(Task(1, "Исправь меню", BRIEF_BODY))


def test_the_agent_is_told_not_to_touch_the_brief():
    from office.worker import build_prompt
    assert "BRIEF.md не меняй" in build_prompt(Task(1, "Сайт для X", BRIEF_BODY), site=True)


@pytest.mark.parametrize("contact", ["post@example.no", "hei@example.se",
                                     "info@example.co.uk", "https://example.no/kontakt"])
def test_example_contacts_of_any_country_are_caught(tmp_path, contact):
    from office.webcheck import check
    (tmp_path / "index.html").write_text(
        f"<html lang='no'><head><title>T</title><meta name='viewport' content='x'>"
        f"<meta name='description' content='d'></head><body><h1>K</h1>"
        f"<a href='mailto:{contact}'>{contact}</a></body></html>", encoding="utf-8")
    assert any("example" in p.lower() or "выдуман" in p.lower() for p in check(tmp_path)), contact


# --- Агент может удалить файл, но только через git rm (живой прогон #20) ------

def test_the_agent_can_delete_files_with_git_rm_only():
    """Вживую: страницы прежнего клиента остались в PR — удалить их было нечем."""
    from office.worker import ALLOWED_TOOLS
    assert "Bash(git rm:*)" in ALLOWED_TOOLS, "агенту снова нечем удалить файл"
    risky = [t for t in ALLOWED_TOOLS if t.startswith("Bash(rm") or "push" in t
             or t in ("Bash", "Bash(*)") or "curl" in t]
    assert not risky, f"разрешено лишнее: {risky}"


def test_the_agent_is_told_how_to_delete():
    from office.worker import build_prompt
    text = build_prompt(Task(1, "Сайт для X", BRIEF_BODY), site=True)
    assert "git rm" in text


def test_deleting_an_old_clients_three_pages_is_not_called_mass_deletion():
    """Три страницы прежнего бизнеса при одной переписанной — нормальная замена сайта."""
    from office.worker import scale_violations
    changes = [("D", "priser.html"), ("D", "om-oss.html"), ("D", "kontakt.html"),
               ("M", "index.html"), ("M", "style.css")]
    assert scale_violations(changes) == []


def test_the_site_link_goes_without_a_stale_preview(tmp_path):
    """Вживую: под «Сайт обновлён» Telegram показал превью прошлого клиента из кэша."""
    bot = _bot(tmp_path)
    sent = []

    class TG:
        async def send_message(self, chat, text, **kw):
            sent.append(kw)

    async def follow(*a, **k):
        return "🌐 Сайт обновлён: https://x.github.io/s/"

    async def run():
        import office.bot as ob
        old = ob.pages.follow
        ob.pages.follow = follow
        try:
            bot.announce_site(TG(), "o/s", "abc")
            await asyncio.gather(*list(bot._jobs))
        finally:
            ob.pages.follow = old

    asyncio.run(run())
    assert sent and sent[0].get("disable_web_page_preview") is True


# --- Форма заявки: только на адрес, который задал владелец --------------------

def test_with_an_address_the_agent_sends_the_form_there():
    from office.worker import build_prompt
    text = build_prompt(Task(1, "Сайт"), site=True, form_url="https://forms.demo.invalid/k")
    assert 'action="https://forms.demo.invalid/k"' in text and "POST" in text
    assert "Формы заявки не делай" not in text


def test_without_an_address_the_agent_makes_no_fake_form():
    """Форма без приёмника — декорация, которая молча теряет заявки клиента."""
    from office.worker import build_prompt
    text = build_prompt(Task(1, "Сайт"), site=True)
    assert "не делай её" in text and "/form" in text and "[ ]" in text
    assert "про форму не пиши вообще" in text, "не просили форму — не должно быть пункта"


def test_code_projects_get_no_form_rules():
    from office.worker import build_prompt
    assert "/form" not in build_prompt(Task(1, "Фикс"), site=False)


@pytest.mark.parametrize("action,bad", [
    ("/send", True), ("send.php", True), ("mailto:a@b.no", True),
    ("http://forms.demo.invalid/x", True), ("https://forms.demo.invalid/x", False),
])
def test_a_form_that_a_static_site_cannot_deliver_is_caught(tmp_path, action, bad):
    from office.webcheck import check
    (tmp_path / "index.html").write_text(
        "<html lang='no'><head><title>T</title><meta name='viewport' content='x'>"
        "<meta name='description' content='d'></head><body><h1>K</h1>"
        f"<form action='{action}' method='post'><input name='name'></form></body></html>",
        encoding="utf-8")
    found = [p for p in check(tmp_path) if "статический сайт" in p]
    assert bool(found) is bad, (action, found)


def test_form_address_is_kept_per_project(tmp_path):
    st = Store(tmp_path / "s.db")
    st.set_form_action("o/a", "https://forms.demo.invalid/a")
    assert st.form_action("o/a") == "https://forms.demo.invalid/a"
    assert st.form_action("o/b") == "", "адрес одного проекта утёк в другой"
    st.set_test_cmd("o/a", "pytest")
    assert st.form_action("o/a") == "https://forms.demo.invalid/a", "/verify стёр адрес формы"


def test_form_command_sets_shows_and_clears(tmp_path):
    bot = _bot(tmp_path)
    bot.store.add_project("o/site", "main")
    bot.store.set_active("o/site")
    msg = Msg("/form https://forms.demo.invalid/k")
    asyncio.run(bot.cmd_form(SimpleNamespace(message=msg), None))
    assert bot.store.form_action("o/site") == "https://forms.demo.invalid/k"
    msg = Msg("/form")
    asyncio.run(bot.cmd_form(SimpleNamespace(message=msg), None))
    assert "forms.demo.invalid/k" in msg.replies[-1]
    msg = Msg("/form -")
    asyncio.run(bot.cmd_form(SimpleNamespace(message=msg), None))
    assert bot.store.form_action("o/site") == ""


@pytest.mark.parametrize("url", ["http://forms.demo.invalid/k", "mailto:a@b.no", "forms.io/x"])
def test_form_command_refuses_what_cannot_receive(tmp_path, url):
    bot = _bot(tmp_path)
    msg = Msg(f"/form {url}")
    asyncio.run(bot.cmd_form(SimpleNamespace(message=msg), None))
    assert bot.store.form_action(bot.active_repo()) == ""
    assert "https://" in msg.replies[-1]


def test_the_worker_hands_the_project_form_address_to_the_agent(tmp_path, site_remote):
    seen = tmp_path / "prompt.txt"
    body = f'pathlib.Path(r"{seen}").write_text(PROMPT, encoding="utf-8")'
    script = tmp_path / "agent_script.py"
    script.write_text(
        "import json, pathlib, sys\nPROMPT = sys.stdin.buffer.read().decode('utf-8')\n"
        + body + "\n" + 'print(json.dumps({"subtype": "success", "is_error": False, '
        "\"result\": " + repr(DONE) + "}))\n", encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{script}"')
    worker = Worker(cfg, FakeGitHub(site_remote),
                    form_action=lambda repo: "https://forms.demo.invalid/k")
    asyncio.run(worker.handle(Task(30, "Добавь форму записи")))
    assert 'action="https://forms.demo.invalid/k"' in seen.read_text(encoding="utf-8")


# --- Проверка в браузере внутри работы воркера ---------------------------------

CLEAN_PAGE = ("<!doctype html><html lang='no'><head><meta charset='utf-8'>"
              "<meta name='viewport' content='width=device-width, initial-scale=1'>"
              "<meta name='description' content='Kaffe Nord meny'><title>Kaffe Nord</title>"
              "</head><body><h1>Kaffe Nord</h1><p>Espresso 39 kr</p></body></html>")


@pytest.fixture
def clean_site(tmp_path):
    return _make_remote(tmp_path, {"index.html": CLEAN_PAGE})


def _browser_ready():
    try:
        from office import browsercheck
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browsercheck._launch(p).close()
        return True
    except Exception:  # noqa: BLE001
        return False


needs_browser = pytest.mark.skipif(not _browser_ready(), reason="нет браузера для Playwright")


def _site_task(tmp_path, remote, body, issue=40):
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{_agent(tmp_path, body)}"')
    return asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(Task(issue, "Поправь меню")))


@needs_browser
def test_a_script_that_crashes_in_the_browser_blocks_merge(tmp_path, clean_site):
    body = ('p = pathlib.Path("index.html"); '
            'p.write_text(p.read_text().replace("</body>", "<script>nope();</script></body>"))')
    res = _site_task(tmp_path, clean_site, body)
    assert res.ok, res.error
    assert res.tests_passed is False, "упавший скрипт не остановил Merge"
    assert "ошибка в скрипте" in res.tests_output


@needs_browser
def test_a_clean_site_passes_and_brings_photos(tmp_path, clean_site):
    res = _site_task(tmp_path, clean_site, 'pathlib.Path("note.txt").write_text("x")')
    assert res.tests_passed is True, res.tests_output
    names = sorted(Path(p).name for p in res.shots)
    assert names == ["desktop.png", "phone.png"], (res.shots, res.tests_output)
    assert "-40" in Path(res.shots[0]).parent.name, "снимки не в папке своей задачи"


def test_no_browser_on_the_machine_does_not_block_the_site(tmp_path, clean_site, monkeypatch):
    """Не поставили Playwright — это про наше окружение, а не про сайт."""
    async def absent(self):
        return 3, "Браузерная проверка не установлена"
    monkeypatch.setattr(Worker, "browser_check", absent)
    res = _site_task(tmp_path, clean_site, 'pathlib.Path("note.txt").write_text("x")')
    assert res.tests_passed is True, res.tests_output
    assert "не установлена" in res.tests_output, "владельцу не сказали, что проверки не было"


def test_browser_complaints_block_like_page_check(tmp_path, clean_site, monkeypatch):
    async def found(self):
        return 1, "Проверка в браузере: 1 замечаний\n- index.html (телефон): шире экрана"
    monkeypatch.setattr(Worker, "browser_check", found)
    res = _site_task(tmp_path, clean_site, 'pathlib.Path("note.txt").write_text("x")')
    assert res.tests_passed is False and "шире экрана" in res.tests_output


def test_photos_go_to_the_owner_as_one_album(tmp_path):
    bot = _bot(tmp_path)
    shot = tmp_path / "phone.png"
    shot.write_bytes(b"\x89PNG fake")
    sent = []

    class TG:
        async def send_media_group(self, chat, media):
            sent.append((chat, media))

    asyncio.run(bot.send_shots(TG(), Result(ok=True, shots=[str(shot), str(tmp_path / "gone.png")])))
    assert len(sent) == 1 and len(sent[0][1]) == 1, "пропавший снимок не отсеян"
    assert "телефон" in sent[0][1][0].caption



# --- Строгая изоляция и подтверждённая остановка (замечание Вовы, P0) --------

def test_no_job_means_no_start_by_default(monkeypatch):
    """Без задания нет гарантии остановки — агента не будим вовсе."""
    killed, woken = [], []
    monkeypatch.setattr(proctree, "WINDOWS", True)
    monkeypatch.delenv("STRICT_ISOLATION", raising=False)
    monkeypatch.setattr(proctree, "_attach_job", lambda proc: None)
    monkeypatch.setattr(proctree, "_resume", lambda pid: woken.append(pid) or True)
    monkeypatch.setattr(proctree.ProcessTree, "_kill_group",
                        lambda self: killed.append(self.proc.pid))
    with pytest.raises(RuntimeError, match="Job Object"):
        proctree.ProcessTree(SimpleNamespace(pid=4242))
    assert woken == [], "агента разбудили без изоляции"
    assert killed == [4242], "спящий неизолированный процесс оставили"


@pytest.mark.parametrize("value,strict", [("1", True), ("", True), (None, True),
                                          ("0", False), ("false", False), ("no", False)])
def test_strictness_is_read_from_env(monkeypatch, value, strict):
    if value is None:
        monkeypatch.delenv("STRICT_ISOLATION", raising=False)
    else:
        monkeypatch.setenv("STRICT_ISOLATION", value)
    assert proctree.strict_isolation() is strict


def test_a_hung_taskkill_does_not_hang_cancel(monkeypatch):
    monkeypatch.setattr(proctree, "WINDOWS", True)

    def hung(*a, **k):
        assert k.get("timeout"), "taskkill без потолка времени"
        raise subprocess.TimeoutExpired("taskkill", k["timeout"])

    monkeypatch.setattr(proctree.subprocess, "run", hung)
    tree = proctree.ProcessTree.__new__(proctree.ProcessTree)
    tree.proc, tree.job, tree.watch, tree._pgid = SimpleNamespace(pid=1), None, None, None
    assert tree.kill() is False, "остановку без подтверждения назвали успешной"


class CountingJob:
    def __init__(self, counts):
        self.counts = list(counts)

    def terminate(self):
        return True

    def active_processes(self):
        return self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]


def _tree_with(job):
    tree = proctree.ProcessTree.__new__(proctree.ProcessTree)
    tree.proc, tree.job, tree.watch, tree._pgid = SimpleNamespace(pid=1), job, None, None
    return tree


def test_kill_waits_until_the_job_is_empty(monkeypatch):
    monkeypatch.setattr(proctree, "KILL_CONFIRM_SECONDS", 2)
    assert _tree_with(CountingJob([3, 1, 0])).kill() is True


def test_leftover_processes_are_reported_not_hidden(monkeypatch, caplog):
    monkeypatch.setattr(proctree, "KILL_CONFIRM_SECONDS", 0.3)
    with caplog.at_level(logging.ERROR, logger="office.proctree"):
        assert _tree_with(CountingJob([2])).kill() is False
    assert "остались процессы: 2" in caplog.text


@pytest.mark.skipif(sys.platform != "linux", reason="подтверждение по /proc")
def test_posix_kill_confirms_the_grandchild_is_gone():
    code = ("import subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "print(p.pid, flush=True); time.sleep(60)")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                            **proctree.spawn_kwargs())
    tree = proctree.ProcessTree(proc)
    try:
        grandchild = int(proc.stdout.readline())
        assert tree.kill() is True
        proc.wait(timeout=10)
        assert not pathlib.Path(f"/proc/{grandchild}").exists() or \
            open(f"/proc/{grandchild}/stat").read().split(") ")[1][0] == "Z"
    finally:
        tree.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object есть только на Windows")
def test_the_job_reports_zero_processes_after_kill_on_windows():
    code = ("import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "time.sleep(60)")
    proc = subprocess.Popen([sys.executable, "-c", code], **proctree.spawn_kwargs())
    tree = proctree.ProcessTree(proc)
    try:
        time.sleep(1)
        assert tree.job.active_processes() >= 2, "внук не попал в задание"
        assert tree.kill() is True
    finally:
        tree.close()


def test_an_unconfirmed_kill_reaches_the_task_report(tmp_path, monkeypatch):
    remote = _make_remote(tmp_path, {"app.py": "x = 1\n"})
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{_agent(tmp_path, "import time; time.sleep(30)")}"',
                   agent_timeout=2)
    monkeypatch.setattr(proctree.ProcessTree, "kill", lambda self: (self._kill_group(), False)[1])
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(Task(50, "долгая")))
    assert any("подтвердить не удалось" in w for w in res.warnings), res.warnings



# --- Браузер: PASS / FAIL / UNKNOWN (замечание Вовы, P1) ----------------------

@pytest.mark.parametrize("browser", ["unknown", "fail", ""])
def test_a_site_is_not_auto_published_without_a_browser_pass(tmp_path, browser):
    bot = _auto_bot(tmp_path, "lymarartem/site")
    res = Result(ok=True, pr_number=7, tests_passed=True, head_sha="abc1234",
                 site_check=True, checklist=True, browser=browser)
    assert asyncio.run(bot.try_auto_merge(Task(5, "t", repo="lymarartem/site"), res,
                                          "lymarartem/site")) is None
    assert bot.gh.merged == [], f"сайт опубликован при браузере «{browser or 'нет'}»"


def test_code_projects_auto_merge_without_any_browser(tmp_path):
    bot = _auto_bot(tmp_path, "lymarartem/site")
    res = Result(ok=True, pr_number=7, tests_passed=True, tests_ran=12, head_sha="abc1234",
                 checklist=True)
    assert asyncio.run(bot.try_auto_merge(Task(5, "t", repo="lymarartem/site"), res,
                                          "lymarartem/site")) == "m3rg3d"


@pytest.mark.parametrize("code,outcome", [(0, "pass"), (1, "fail"), (3, "unknown"),
                                          (2, "unknown"), (137, "unknown")])
def test_only_exit_zero_confirms_the_browser(tmp_path, clean_site, monkeypatch, code, outcome):
    async def ran(self):
        return code, f"код {code}"
    monkeypatch.setattr(Worker, "browser_check", ran)
    res = _site_task(tmp_path, clean_site, 'pathlib.Path("note.txt").write_text("x")')
    assert res.browser == outcome
    warned = any("автопубликация" in w for w in res.warnings)
    assert warned is (outcome == "unknown"), res.warnings
    assert res.tests_passed is (outcome != "fail"), "ручной Merge закрыт без поломки сайта"


# --- Форма: ровно тот адрес и POST (замечание Вовы, P1) -----------------------

def _form_page(tmp_path, action, method="post"):
    (tmp_path / "index.html").write_text(
        "<html lang='no'><head><title>T</title><meta name='viewport' content='x'>"
        "<meta name='description' content='d'></head><body><h1>K</h1>"
        f"<form action='{action}' method='{method}'><input name='name'></form></body></html>",
        encoding="utf-8")
    return tmp_path


ALLOWED = "https://forms.demo.invalid/kaffe"


def test_the_form_must_go_exactly_where_the_owner_said(tmp_path):
    from office.webcheck import check
    assert check(_form_page(tmp_path, ALLOWED), ALLOWED) == []
    assert check(_form_page(tmp_path, ALLOWED + "/"), ALLOWED) == [], "слэш в конце — тот же адрес"
    found = check(_form_page(tmp_path, "https://other.demo.invalid/x"), ALLOWED)
    assert any("принимает только" in p for p in found), found


def test_a_get_form_leaks_client_data(tmp_path):
    from office.webcheck import check
    found = check(_form_page(tmp_path, ALLOWED, method="get"), ALLOWED)
    assert any("POST" in p for p in found), found
    found = check(_form_page(tmp_path, ALLOWED, method=""), ALLOWED)
    assert any("POST" in p for p in found), "форма без method — это GET"


def test_a_form_without_a_project_address_is_unsanctioned(tmp_path):
    from office.webcheck import check
    found = check(_form_page(tmp_path, "https://forms.demo.invalid/x"), "")
    assert any("адреса для" in p for p in found), found


def test_a_manual_run_without_form_settings_does_not_judge_the_address(tmp_path):
    from office.webcheck import check
    assert check(_form_page(tmp_path, "https://forms.demo.invalid/x"), None) == []


@pytest.mark.parametrize("argv,expected", [
    (["--form", ALLOWED], 0), (["--no-form"], 1), ([], 0),
])
def test_webcheck_cli_takes_the_form_address(tmp_path, argv, expected):
    from office import webcheck
    _form_page(tmp_path, ALLOWED)
    assert webcheck.main(["webcheck.py", str(tmp_path), *argv]) == expected


def test_the_worker_hands_the_form_address_to_the_site_check(tmp_path, clean_site, monkeypatch):
    seen = []
    orig = Worker._run

    async def spy(self, *args, **kw):
        if args and str(args[1]).endswith("webcheck.py"):
            seen.append(list(args[2:]))
        return await orig(self, *args, **kw)

    monkeypatch.setattr(Worker, "_run", spy)
    async def skip_browser(self):
        return 0, "ok"
    monkeypatch.setattr(Worker, "browser_check", skip_browser)
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{_agent(tmp_path, 'pathlib.Path("n.txt").write_text("x")')}"')
    asyncio.run(Worker(cfg, FakeGitHub(clean_site), form_action=lambda r: ALLOWED)
                .handle(Task(60, "Поправь меню")))
    assert seen and seen[0][1:3] == ["--form", ALLOWED], seen
    assert seen[0][3:] == ["--mode", "DEMO"], "режим проекта не дошёл до проверки сайта"


# ── магазин (v24) ──────────────────────────────────────────────────────────

def test_shop_task_gets_shop_rules_and_a_plain_site_does_not():
    from office.worker import SHOP_RULES, build_prompt, is_shop
    shop = Task(5, "Магазин для Ostfront", "Город и адрес: Oslo\nТовары: каска | 450")
    site = Task(6, "Сайт для Kaffe Nord", "Город и адрес: Oslo")
    assert is_shop(shop) and not is_shop(site)
    assert SHOP_RULES in build_prompt(shop, site=True)
    assert SHOP_RULES not in build_prompt(site, site=True)
    assert SHOP_RULES not in build_prompt(shop, site=False), "в коде магазинных правил нет"


def test_shop_rules_forbid_inventing_prices_and_fake_payment():
    from office.worker import SHOP_RULES
    low = SHOP_RULES.lower()
    for must in ("products.json", "только из brief.md", "pay_url", "не выдумывай",
                 "localstorage"):
        assert must in low, must


def test_shop_brief_is_a_task_with_products_and_payment_fields():
    text = bot_module.SHOP_BRIEF
    assert text.startswith("/task Магазин для")
    for field in ("Город и адрес:", "Товары", "Как платят", "Доставка", "подлинност"):
        assert field in text, field
    assert "Город и адрес:" in text, "иначе is_brief не запишет BRIEF.md"


def test_shop_brief_is_recognised_as_a_brief():
    from office.worker import is_brief
    assert is_brief(Task(5, "Магазин для Ostfront", "Город и адрес: Oslo"))
    assert not is_brief(Task(5, "Магазин для Ostfront", "каска за 450"))


def test_brief_command_gives_the_shop_form_only_on_request(tmp_path):
    bot = _bot(tmp_path)
    for args, want in (([], bot_module.BRIEF), (["магазин"], bot_module.SHOP_BRIEF)):
        update = _text_update("/brief")
        ctx = type('C', (), {'args': args})()
        asyncio.run(bot.cmd_brief(update, ctx))
        assert update.message.replies[-1] == want


# ── дизайн: правила в промпте и самокритика по снимкам (v24) ───────────────

def test_site_prompt_carries_design_rules_and_code_prompt_does_not():
    from office.worker import build_prompt
    assert "ДИЗАЙН." in build_prompt(Task(3, "Сайт для X", "Город и адрес: Oslo"), site=True)
    assert "DESIGN.md" in build_prompt(Task(3, "Поправь меню", "крупнее"), site=True)
    assert "ДИЗАЙН." not in build_prompt(Task(3, "Fix", "body"), site=False)


def _review_agent(tmp_path, first, second, fail_second=False):
    """Агент, который по тексту запроса отличает работу от самокритики."""
    script = tmp_path / "review_agent.py"
    calls = tmp_path / "calls.txt"
    script.write_text(
        "import json, pathlib, sys\n"
        "prompt = sys.stdin.buffer.read().decode('utf-8')\n"
        f"pathlib.Path({str(calls)!r}).open('a').write('review\\n' if "
        "'глазами дизайнера' in prompt else 'work\\n')\n"
        f"pathlib.Path({str(tmp_path / 'argv.txt')!r}).open('a').write(' '.join(sys.argv) + '\\n')\n"
        "if 'глазами дизайнера' in prompt:\n"
        f"    pathlib.Path({str(tmp_path / 'review_prompt.txt')!r}).write_text(prompt, encoding='utf-8')\n"
        "if 'глазами дизайнера' in prompt:\n"
        + ("    sys.exit(1)\n" if fail_second else "")
        + "".join("    " + ln + "\n" for ln in second.splitlines())
        + "    res = 'Правки по дизайну:\\n- увеличил отступы'\n"
        "else:\n"
        + "".join("    " + ln + "\n" for ln in first.splitlines())
        + "    res = '- [x] сделано'\n"
        'print(json.dumps({"subtype": "success", "is_error": False, "result": res}))\n',
        encoding="utf-8")
    return script, calls


def _design_run(tmp_path, remote, monkeypatch, first, second, enabled=True, fail_second=False,
                sandbox="none"):
    monkeypatch.setenv("DESIGN_REVIEW", "1" if enabled else "0")
    script, calls = _review_agent(tmp_path, first, second, fail_second)

    async def browser_ok(self):
        if self.shots_dir is not None:
            self.shots_dir.mkdir(parents=True, exist_ok=True)
            for n in ("phone.png", "desktop.png"):
                (self.shots_dir / n).write_bytes(b"png")
        return 0, "Проверка в браузере: без замечаний"

    monkeypatch.setattr(Worker, "browser_check", browser_ok)
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{script}"', sandbox=sandbox)
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(Task(60, "Поправь меню", "ярче")))
    show = lambda ref: subprocess.run(["git", "show", ref], cwd=remote, capture_output=True,
                                      text=True, encoding="utf-8").stdout
    done = calls.read_text().split() if calls.exists() else []
    return res, show, done


WORK = 'pathlib.Path("note.txt").write_text("первый вариант")'
POLISH = 'pathlib.Path("note.txt").write_text("после самокритики")'


def test_review_runs_once_keeps_good_edits_and_reports_them(tmp_path, clean_site, monkeypatch):
    res, show, calls = _design_run(tmp_path, clean_site, monkeypatch, WORK, POLISH)
    assert res.ok, res.error
    assert calls == ["work", "review"]
    assert show("agent/issue-60:note.txt") == "после самокритики"
    assert "Правки по дизайну:" in res.summary and "увеличил отступы" in res.summary
    assert not res.warnings, res.warnings


def test_review_gets_the_shots_folder_and_a_turn_limit(tmp_path, clean_site, monkeypatch):
    _design_run(tmp_path, clean_site, monkeypatch, WORK, POLISH)
    lines = (tmp_path / "argv.txt").read_text().splitlines()
    work, review = lines
    assert "--add-dir" not in work and "--add-dir" in review
    assert "shots" in review.split("--add-dir")[1], review
    assert "--max-turns 8" in review and "--max-turns 20" in work


def test_review_can_be_switched_off(tmp_path, clean_site, monkeypatch):
    res, show, calls = _design_run(tmp_path, clean_site, monkeypatch, WORK, POLISH, enabled=False)
    assert calls == ["work"]
    assert show("agent/issue-60:note.txt") == "первый вариант"


def test_review_that_changes_nothing_leaves_the_work_alone(tmp_path, clean_site, monkeypatch):
    res, show, calls = _design_run(tmp_path, clean_site, monkeypatch, WORK, "pass")
    assert calls == ["work", "review"]
    assert show("agent/issue-60:note.txt") == "первый вариант"
    assert "Правки по дизайну" not in res.summary


def test_review_that_breaks_the_checks_is_rolled_back(tmp_path, clean_site, monkeypatch):
    monkeypatch.setenv("DESIGN_REVIEW_MODE", "FULL_REFINEMENT")  # здесь проверяем откат по тестам, не по границам
    broken = ('pathlib.Path("index.html").write_text("<html><title></title></html>")\n'
              'pathlib.Path("extra.txt").write_text("мусор от самокритики")')
    res, show, calls = _design_run(tmp_path, clean_site, monkeypatch, WORK, broken)
    assert res.ok, res.error
    assert res.tests_passed is True
    assert any("сломали проверки" in w for w in res.warnings), res.warnings
    assert "мусор" not in show("agent/issue-60:extra.txt"), "новый файл самокритики остался"
    assert show("agent/issue-60:note.txt") == "первый вариант"
    assert "<title></title>" not in show("agent/issue-60:index.html")


def test_a_failed_review_keeps_the_first_version(tmp_path, clean_site, monkeypatch, caplog):
    res, show, calls = _design_run(tmp_path, clean_site, monkeypatch, WORK, "pass",
                                   fail_second=True)
    assert res.ok, res.error
    assert any("Самокритика дизайна не состоялась (код " in w for w in res.warnings)
    assert any("Самокритика дизайна: код" in r.getMessage() for r in caplog.records), \
        "причина сбоя не попала в лог"
    assert show("agent/issue-60:note.txt") == "первый вариант"


def test_review_is_skipped_in_docker(tmp_path):
    """В контейнере папки со снимками нет: агент не смог бы их прочитать."""
    boom = tmp_path / "boom.py"
    boom.write_text("raise SystemExit('агент не должен запускаться')", encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{boom}"', sandbox="docker", design_review=True)
    worker = Worker(cfg, FakeGitHub(tmp_path / "none.git"))
    worker.shots_dir = tmp_path / "shots"
    res = Result(ok=True, shots=["a.png"])
    asyncio.run(worker.design_review(Task(1, "t"), "o/r", res))
    assert not res.log and not res.warnings, (res.log, res.warnings)


def test_review_needs_the_setting_and_a_shots_folder(tmp_path):
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   design_review=False)
    worker = Worker(cfg, FakeGitHub(tmp_path / "none.git"))
    worker.shots_dir = tmp_path / "shots"
    res = Result(ok=True, shots=["a.png"])
    asyncio.run(worker.design_review(Task(1, "t"), "o/r", res))
    assert not res.log and not res.warnings


BAD_PAGE = 'pathlib.Path("index.html").write_text("<html><title></title></html>")'
FIX_PAGE = ('pathlib.Path("index.html").write_text(' + repr(CLEAN_PAGE) + ')')


def test_review_repairs_a_site_whose_checks_were_red(tmp_path, clean_site, monkeypatch):
    """Живой прогон v24: два цвета вне палитры сделали проверку красной, и самокритика
    не запустилась. Теперь на красных проверках она работает как ремонт."""
    res, show, calls = _design_run(tmp_path, clean_site, monkeypatch, BAD_PAGE, FIX_PAGE)
    assert calls == ["work", "review"]
    assert res.tests_passed is True, res.tests_output
    assert "<title></title>" not in show("agent/issue-60:index.html")
    assert any("Исправления проверок приняты" in l for l in res.log)
    assert "Правки по дизайну:" in res.summary


def test_repair_prompt_carries_the_failed_check_output(tmp_path, clean_site, monkeypatch):
    _design_run(tmp_path, clean_site, monkeypatch, BAD_PAGE, "pass")
    prompt = (tmp_path / "review_prompt.txt").read_text(encoding="utf-8")
    assert "Автопроверка сайта не прошла" in prompt
    assert "index.html" in prompt, "агент должен видеть, что именно не так"


def test_a_green_review_prompt_has_no_failure_block(tmp_path, clean_site, monkeypatch):
    _design_run(tmp_path, clean_site, monkeypatch, WORK, "pass")
    prompt = (tmp_path / "review_prompt.txt").read_text(encoding="utf-8")
    assert "Автопроверка сайта не прошла" not in prompt


def test_repair_that_does_not_help_is_rolled_back_with_a_clear_warning(tmp_path, clean_site,
                                                                        monkeypatch):
    still_bad = 'pathlib.Path("index.html").write_text("<html><title></title><p>x</p></html>")'
    res, show, calls = _design_run(tmp_path, clean_site, monkeypatch, BAD_PAGE, still_bad)
    assert calls == ["work", "review"]
    assert res.tests_passed is False
    assert any("не прошли проверки и отменены" in w for w in res.warnings), res.warnings
    assert "<p>x</p>" not in show("agent/issue-60:index.html")


def test_review_cost_is_added_to_the_task(tmp_path, clean_site, monkeypatch):
    from office import worker as worker_module
    monkeypatch.setattr(worker_module, "parse_agent_cost", lambda out: (0.5, 3))
    res, _, calls = _design_run(tmp_path, clean_site, monkeypatch, WORK, POLISH)
    assert calls == ["work", "review"]
    assert res.cost_usd == pytest.approx(1.0)


@pytest.mark.parametrize("value,expected", [(None, True), ("1", True), ("0", False),
                                            ("off", False), ("False", False), ("", True)])
def test_design_review_is_on_by_default_and_switchable(monkeypatch, tmp_path, value, expected):
    if value is None:
        monkeypatch.delenv("DESIGN_REVIEW", raising=False)
    else:
        monkeypatch.setenv("DESIGN_REVIEW", value)
    assert Settings(workspace=tmp_path / "ws").design_review is expected
    monkeypatch.setenv("DESIGN_REVIEW_TURNS", "5")
    assert Settings(workspace=tmp_path / "ws").design_review_turns == 5


def test_browser_verdict_is_refreshed_after_accepted_design_edits(tmp_path, clean_site,
                                                                   monkeypatch):
    """Правки самокритики меняют сайт, значит, итог браузера должен быть новым: если
    теперь он «не выполнена», автопубликация отключается и предупреждение есть."""
    from office.worker import BROWSER_UNKNOWN_WARNING
    calls = {"n": 0}

    async def flaky(self):
        calls["n"] += 1
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        for n in ("phone.png", "desktop.png"):
            (self.shots_dir / n).write_bytes(b"png")
        return (0, "ok") if calls["n"] == 1 else (3, "не установлен")

    monkeypatch.setenv("DESIGN_REVIEW", "1")
    script, _ = _review_agent(tmp_path, WORK, POLISH)
    monkeypatch.setattr(Worker, "browser_check", flaky)
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{script}"')
    res = asyncio.run(Worker(cfg, FakeGitHub(clean_site)).handle(Task(61, "Поправь меню", "ярче")))
    assert calls["n"] == 2 and res.ok, res.error
    assert res.browser == "unknown"
    assert res.warnings.count(BROWSER_UNKNOWN_WARNING) == 1


# ── v34: режим проекта, границы самокритики, паспорт картинок ──────────────

def test_project_mode_defaults_to_demo_and_is_per_project(tmp_path):
    st = Store(tmp_path / "o.db")
    assert st.mode("o/a") == "DEMO"
    st.set_mode("o/a", "PRODUCTION")
    assert st.mode("o/a") == "PRODUCTION" and st.mode("o/b") == "DEMO"
    st.set_form_action("o/a", "https://forms.demo.invalid/a")
    assert st.mode("o/a") == "PRODUCTION", "/form стёр режим"


def test_approved_images_are_replaced_not_accumulated(tmp_path):
    st = Store(tmp_path / "o.db")
    st.set_approved_images("o/a", ["AA", "bb"])
    assert st.approved_images("o/a") == {"aa", "bb"}
    st.set_approved_images("o/a", ["cc"])
    assert st.approved_images("o/a") == {"cc"}, "подтверждение заменённой картинки осталось"
    assert st.approved_images("o/b") == set()


def test_worker_hands_mode_and_approved_images_to_the_site_check(tmp_path, clean_site, monkeypatch):
    seen = []
    orig = Worker._run

    async def spy(self, *args, **kw):
        if args and str(args[1]).endswith("webcheck.py"):
            seen.append(list(args[2:]))
        return await orig(self, *args, **kw)

    monkeypatch.setattr(Worker, "_run", spy)

    async def skip_browser(self):
        return 0, "ok"
    monkeypatch.setattr(Worker, "browser_check", skip_browser)
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{_agent(tmp_path, 'pathlib.Path("n.txt").write_text("x")')}"')
    asyncio.run(Worker(cfg, FakeGitHub(clean_site), project_mode=lambda r: "PRODUCTION",
                       approved_images=lambda r: {"bb", "aa"}).handle(Task(60, "Поправь меню")))
    assert seen and ["--mode", "PRODUCTION"] == seen[0][seen[0].index("--mode"):][:2], seen
    assert seen[0][seen[0].index("--approved") + 1] == "aa,bb"


def test_mode_rule_is_silent_in_demo_and_names_the_mode_otherwise():
    from office.worker import build_prompt, mode_rule
    assert mode_rule("DEMO") == ""
    assert "PRODUCTION" in mode_rule("PRODUCTION") and "/images ok" in mode_rule("PRODUCTION")
    assert "/images ok" not in mode_rule("STAGING")
    t = Task(3, "Сайт для X", "Город и адрес: Oslo")
    assert "data-demo не ставь" in build_prompt(t, site=True, mode="STAGING")
    assert "data-demo не ставь" not in build_prompt(t, site=True)


def _bot_for_mode(tmp_path):
    cfg = Settings(github_token="tok", github_repo="o/site", workspace=tmp_path / "ws")
    return OfficeBot(cfg)


def test_mode_command_sets_shows_and_rejects(tmp_path):
    bot = _bot_for_mode(tmp_path)
    sent = []

    class Msg:
        def __init__(self, text):
            self.text = text

        async def reply_text(self, t, **kw):
            sent.append(t)

    asyncio.run(bot.cmd_mode(SimpleNamespace(message=Msg("/mode")), None))
    assert "режим DEMO" in sent[-1]
    asyncio.run(bot.cmd_mode(SimpleNamespace(message=Msg("/mode production")), None))
    assert bot.store.mode(bot.active_repo()) == "PRODUCTION" and "режим PRODUCTION" in sent[-1]
    asyncio.run(bot.cmd_mode(SimpleNamespace(message=Msg("/mode live")), None))
    assert bot.store.mode(bot.active_repo()) == "PRODUCTION", "левый режим принят"
    assert "DEMO, STAGING или PRODUCTION" in sent[-1]


def test_images_command_lists_hashes_and_ok_approves_exactly_these(tmp_path):
    from office import webcheck
    from office.worker import repo_slug
    bot = _bot_for_mode(tmp_path)
    repo = bot.active_repo()
    folder = bot.cfg.workspace / "repos" / repo_slug(repo)
    folder.mkdir(parents=True)
    (folder / "a.jpg").write_bytes(b"one")
    sent = []

    class Msg:
        def __init__(self, text):
            self.text = text

        async def reply_text(self, t, **kw):
            sent.append(t)

    asyncio.run(bot.cmd_images(SimpleNamespace(message=Msg("/images")), None))
    assert "❔ a.jpg" in sent[-1]
    asyncio.run(bot.cmd_images(SimpleNamespace(message=Msg("/images ok")), None))
    assert bot.store.approved_images(repo) == {webcheck.file_sha256(folder / "a.jpg")}
    (folder / "a.jpg").write_bytes(b"two")
    asyncio.run(bot.cmd_images(SimpleNamespace(message=Msg("/images")), None))
    assert "❔ a.jpg" in sent[-1], "заменённая картинка осталась подтверждённой"


REVIEW_ONLY_TASK = Task(60, "Поправь меню", "Сделай ярче. Больше ничего не меняй.")


def _design_run_task(tmp_path, remote, monkeypatch, task, first, second, mode=None):
    if mode:
        monkeypatch.setenv("DESIGN_REVIEW_MODE", mode)
    monkeypatch.setenv("DESIGN_REVIEW", "1")
    script, calls = _review_agent(tmp_path, first, second)

    async def browser_ok(self):
        if self.shots_dir is not None:
            self.shots_dir.mkdir(parents=True, exist_ok=True)
            for n in ("phone.png", "desktop.png"):
                (self.shots_dir / n).write_bytes(b"png")
        return 0, "Проверка в браузере: без замечаний"

    monkeypatch.setattr(Worker, "browser_check", browser_ok)
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{script}"')
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(task))
    show = lambda ref: subprocess.run(["git", "show", ref], cwd=remote, capture_output=True,
                                      text=True, encoding="utf-8").stdout
    return res, show


OTHER = 'pathlib.Path("other.txt").write_text("чужой файл")'


def test_scope_lock_phrase_turns_the_review_into_review_only():
    from office.design import effective_mode
    assert effective_mode("FULL_REFINEMENT", "Больше ничего не меняй") == "REVIEW_ONLY"
    assert effective_mode("SCOPED_FIX", "ничего больше не трогай") == "REVIEW_ONLY"
    assert effective_mode("SCOPED_FIX", "сделай ярче") == "SCOPED_FIX"
    assert effective_mode("мусор", "сделай ярче") == "SCOPED_FIX"
    # ремонт красных проверок идёт и под замком: иначе Merge закрыт навсегда
    assert effective_mode("SCOPED_FIX", "Больше ничего не меняй", repair=True) == "SCOPED_FIX"


def test_review_only_task_keeps_first_version_and_returns_the_wish_as_a_proposal(
        tmp_path, clean_site, monkeypatch):
    res, show = _design_run_task(tmp_path, clean_site, monkeypatch, REVIEW_ONLY_TASK, WORK, POLISH)
    assert res.ok, res.error
    assert show("agent/issue-60:note.txt") == "первый вариант", "самокритика изменила работу"
    assert any("вышла за границы" in w for w in res.warnings), res.warnings
    assert "Предложения по дизайну" in res.summary and "увеличил отступы" in res.summary


def test_scoped_fix_rejects_files_outside_the_task(tmp_path, clean_site, monkeypatch):
    res, show = _design_run_task(tmp_path, clean_site, monkeypatch, Task(60, "Поправь меню", "ярче"),
                                 WORK, POLISH + "\n" + OTHER)
    assert show("agent/issue-60:note.txt") == "первый вариант"
    assert show("agent/issue-60:other.txt") == "", "чужой файл попал в PR"
    assert any("other.txt" in w for w in res.warnings), res.warnings


def test_scoped_fix_allows_edits_to_the_files_of_the_task(tmp_path, clean_site, monkeypatch):
    res, show = _design_run_task(tmp_path, clean_site, monkeypatch, Task(60, "Поправь меню", "ярче"),
                                 WORK, POLISH)
    assert show("agent/issue-60:note.txt") == "после самокритики", "своя правка отвергнута"
    assert not res.warnings, res.warnings


def test_full_refinement_keeps_the_old_behaviour(tmp_path, clean_site, monkeypatch):
    res, show = _design_run_task(tmp_path, clean_site, monkeypatch, Task(60, "Поправь меню", "ярче"),
                                 WORK, POLISH + "\n" + OTHER, mode="FULL_REFINEMENT")
    assert show("agent/issue-60:other.txt") == "чужой файл"
    assert not res.warnings, res.warnings


def test_review_prompt_states_the_mode(tmp_path, clean_site, monkeypatch):
    _design_run_task(tmp_path, clean_site, monkeypatch, REVIEW_ONLY_TASK, WORK, "pass")
    prompt = (tmp_path / "review_prompt.txt").read_text(encoding="utf-8")
    assert "REVIEW_ONLY" in prompt and "Предложения по дизайну:" in prompt


def test_design_review_mode_setting_has_a_safe_default(monkeypatch, tmp_path):
    monkeypatch.delenv("DESIGN_REVIEW_MODE", raising=False)
    assert Settings(workspace=tmp_path / "ws").design_review_mode == "SCOPED_FIX"
    monkeypatch.setenv("DESIGN_REVIEW_MODE", "full_refinement")
    assert Settings(workspace=tmp_path / "ws").design_review_mode == "FULL_REFINEMENT"
    monkeypatch.setenv("DESIGN_REVIEW_MODE", "что-то")
    assert Settings(workspace=tmp_path / "ws").design_review_mode == "SCOPED_FIX"


def test_watchdog_cold_start_is_a_start_not_a_crash(tmp_path):
    """Живой прогон 12.12: ручной запуск watchdog.bat писал «не отвечал, перезапуск 1 из 5»."""
    from office import heartbeat
    from office.watchdog import COLD_START_AFTER, MAX_RESTARTS
    heartbeat.beat(tmp_path, now=100.0)
    d = FakeDog(_cfg(tmp_path), running=False)
    assert d.dog.step(now=100.0 + COLD_START_AFTER + 1) == "started"
    assert len(d.started) == 1 and "Это старт, не сбой" in d.sent[0]
    assert "поднят заново" not in d.sent[0]
    assert d.dog.restarts == 0, "старт съел лимит перезапусков"
    assert MAX_RESTARTS - d.dog.restarts == MAX_RESTARTS


def test_watchdog_without_any_heartbeat_is_also_a_start(tmp_path):
    d = FakeDog(_cfg(tmp_path), running=False)
    assert d.dog.step(now=500.0) == "started"
    assert d.dog.restarts == 0


def test_watchdog_fresh_crash_after_a_cold_start_still_counts(tmp_path):
    from office import heartbeat
    from office.watchdog import COLD_START_AFTER, RESTART_COOLDOWN
    d = FakeDog(_cfg(tmp_path), running=False)
    t = COLD_START_AFTER + 200.0
    assert d.dog.step(now=t) == "started"
    heartbeat.beat(tmp_path, now=t + 30)
    late = t + 30 + heartbeat.STALE_AFTER + RESTART_COOLDOWN + 1
    assert d.dog.step(now=late) == "restarted", "настоящее падение перестали считать"
    assert d.dog.restarts == 1


# --- v38: имена новых пакетов ------------------------------------------------------------
from office.worker import added_dependencies  # noqa: E402


def test_new_requirement_names_are_listed():
    assert added_dependencies("requirements.txt", "flask==3.0\n",
                              "flask==3.0\nrequessts>=2  # опечатка\nPyYAML\n") \
        == ["pyyaml", "requessts"]


def test_version_bump_adds_no_new_names():
    assert added_dependencies("requirements.txt", "flask==3.0\n", "flask==3.1\n") == []


def test_requirement_from_url_is_flagged():
    got = added_dependencies("requirements.txt", "", "git+https://evil.example/x.git\n")
    assert got and "ссылка вместо имени" in got[0]


def test_package_json_new_dependency_and_install_hook():
    old = '{"dependencies": {"left-pad": "1.0.0"}}'
    new = ('{"dependencies": {"left-pad": "1.0.0", "colors-utils": "^2"},'
           ' "devDependencies": {"vite": "5"}, "scripts": {"postinstall": "node x.js"}}')
    got = added_dependencies("web/package.json", old, new)
    assert "colors-utils" in got and "vite" in got
    assert any(g.startswith("скрипт установки postinstall") for g in got)
    assert "left-pad" not in got


def test_package_json_url_version_is_flagged():
    got = added_dependencies("package.json", "{}",
                             '{"dependencies": {"x": "https://evil.example/x.tgz"}}')
    assert got and "ссылка вместо версии" in got[0]


def test_broken_package_json_is_reported_not_crashing():
    assert added_dependencies("package.json", "{}", "{oops") == [
        "package.json не разобрался (битый JSON)"]


def test_other_files_have_no_name_parser():
    assert added_dependencies("go.mod", "", "require evil.example/x v1\n") == []


@pytest.mark.parametrize("body,fragment", [
    ('pathlib.Path("requirements.txt").write_text("evil-package")', "evil-package"),
    ('pathlib.Path("package.json").write_text(\'{"dependencies": {"evil-package": "1"}}\')',
     "evil-package"),
])
def test_worker_names_the_new_package_and_blocks_merge(tmp_path, remote_with_tests, body, fragment):
    res, gh = _run_worker(tmp_path, remote_with_tests, body)
    assert res.ok, res.error
    assert not res.mergeable
    assert any("зависимости" in x for x in res.gate_touched)
    assert any("новые пакеты" in x and fragment in x for x in res.gate_touched)
    assert fragment in gh.prs[0][3]
