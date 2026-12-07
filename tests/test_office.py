import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from telegram.ext import CallbackQueryHandler

from office.bot import format_result, parse_task_text
from office.config import Settings
from office.github import GitHub, GitHubError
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
    p = build_prompt(Task(3, "Fix"))
    assert "НОВЫМ файлом tests/test_" in p and "не меняй" in p


def test_agent_args_has_no_push_permission():
    args = agent_args(Settings(agent_cmd="claude"))
    tools = args[args.index("--allowedTools") + 1]
    assert "push" not in tools and args[1] == "-p" and args[0].endswith(("claude", "claude.cmd"))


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

    def clone_url(self, token: str) -> str:
        return str(self.remote)

    def create_pr(self, head, base, title, body):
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
                   agent_cmd=f'"{sys.executable}" "{agent}"', test_cmd="true")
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

def _agent(tmp_path, body):
    script = tmp_path / "agent_script.py"
    script.write_text(
        "import json, pathlib, sys\nsys.stdin.buffer.read()\n" + body + "\n"
        'print(json.dumps({"subtype": "success", "is_error": False, "result": "готово"}))\n',
        encoding="utf-8")
    return script


def _run_worker(tmp_path, remote, body, issue=8):
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{_agent(tmp_path, body)}"',
                   test_cmd=f'"{sys.executable}" -c "pass"')
    gh = FakeGitHub(remote)
    return asyncio.run(Worker(cfg, gh).handle(Task(issue, "Gate"))), gh


@pytest.mark.parametrize("body,reason", [
    ('pathlib.Path("tests/test_a.py").write_text("def test_a():\\n    pass\\n")', "тест изменён"),
    ('pathlib.Path("tests/test_a.py").unlink()', "тест удалён"),
    ('pathlib.Path("tests/conftest.py").write_text("")', "настройки тестов"),
    ('pathlib.Path("tests/helper.py").write_text("x = 1")', "не тест"),
    ('pathlib.Path("pytest.ini").write_text("[pytest]")', "настройки тестов"),
    ('p = pathlib.Path(".github/workflows/x.yml"); p.parent.mkdir(parents=True); p.write_text("x")',
     "CI"),
    ('pathlib.Path("requirements.txt").write_text("evil-package")', "зависимости"),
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


def _registered_commands(app) -> set[str]:
    names = set()
    for handlers in app.handlers.values():
        for h in handlers:
            names |= {str(c) for c in getattr(h, "commands", None) or ()}
    return names


def test_bot_builds_without_network():
    """Проверяем, что нужные команды на месте, а не их количество:
    счётчик ломался бы от любой новой команды, а менять этот тест агенту нельзя."""
    from office.bot import OfficeBot
    cfg = Settings(telegram_token="123:abc", owner_id=1, github_token="t", github_repo="o/r")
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
    res = Result(ok=True, pr_number=9, tests_passed=tests, head_sha="abc1234")
    assert _labels(pr_buttons(res)) == expected


def test_no_merge_button_without_checked_sha():
    res = Result(ok=True, pr_number=9, tests_passed=True)
    assert _labels(pr_buttons(res)) == ["✖️ Закрыть"]


def test_gate_touch_blocks_button_and_is_shown():
    res = Result(ok=True, pr_number=9, tests_passed=True, head_sha="abc1234567",
                 gate_touched=["tests/test_a.py — тест изменён"])
    assert _labels(pr_buttons(res)) == ["✖️ Закрыть"]
    text = format_result(Task(1, "T"), res)
    assert "заблокирован" in text and "tests/test_a.py" in text and "abc1234" in text


def test_no_buttons_when_failed():
    assert pr_buttons(Result(ok=False, error="x")) is None


def _bot():
    return OfficeBot(Settings(telegram_token="1:a", owner_id=1, github_token="t",
                              github_repo="o/r"))


class RecoverGH:
    def open_agent_issues(self):
        return [{"number": 1, "title": "a", "body": ""},
                {"number": 2, "title": "b", "body": ""}]

    def has_open_pr(self, branch):
        return branch == "agent/issue-1"


def test_recover_skips_issues_with_pr_and_dedupes():
    bot = _bot()
    bot.gh = RecoverGH()

    async def run():
        first = await bot.recover()
        second = await bot.recover()
        return first, second, bot.queue.qsize()

    assert asyncio.run(run()) == ([2], [], 1)


class FakeMessage:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text):
        self.replies.append(text)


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

    def merge_pr(self, n, sha):
        if self.error:
            raise self.error
        self.merged.append((n, sha))

    def close_pr(self, n):
        self.closed.append(n)


def test_merge_refused_for_not_green_pr():
    bot = _bot()
    bot.gh = MergeGH()
    q = FakeQuery("merge:5")
    asyncio.run(bot.on_button(FakeUpdate(q), None))
    assert bot.gh.merged == [] and "зелёными" in q.alerts[0]


def test_merge_refused_for_stranger():
    bot = _bot()
    bot.gh = MergeGH()
    bot.green_prs[5] = "abc1234def"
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
    bot.green_prs[5] = "abc1234def"
    q = _press(bot, "merge:5")
    assert bot.gh.merged == [(5, "abc1234def")]  # мёржим именно проверенный коммит
    assert "смёржен" in q.message.replies[0] and "abc1234" in q.message.replies[0]
    _press(bot, "merge:5")  # второе нажатие уже не проходит
    assert bot.gh.merged == [(5, "abc1234def")]


def test_merge_cancelled_when_head_changed_after_check():
    bot = _bot()
    bot.gh = MergeGH(error=GitHubError("HTTP 409: Head branch was modified", 409))
    bot.green_prs[5] = "abc1234def"
    q = _press(bot, "merge:5")
    assert bot.gh.merged == [] and "изменился" in q.message.replies[0]
    assert 5 not in bot.green_prs  # проверка устарела, повторить кнопкой нельзя
    q2 = _press(bot, "merge:5")
    assert "зелёными" in q2.alerts[0] and bot.gh.merged == []


def test_other_merge_errors_keep_the_checked_sha():
    bot = _bot()
    bot.gh = MergeGH(error=GitHubError("HTTP 405: not mergeable", 405))
    bot.green_prs[5] = "abc1234def"
    q = _press(bot, "merge:5")
    assert "Не вышло" in q.message.replies[0] and bot.green_prs[5] == "abc1234def"


def test_close_forgets_the_pr():
    bot = _bot()
    bot.gh = MergeGH()
    bot.green_prs[5] = "abc1234def"
    _press(bot, "close:5")
    assert bot.gh.closed == [5] and 5 not in bot.green_prs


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


def test_startup_silences_token_carrying_url_logs(monkeypatch):
    """httpx печатает URL с токеном бота. Запуск обязан заглушить этот логгер."""
    import logging
    import office.__main__ as entry
    logging.getLogger("httpx").setLevel(logging.INFO)
    monkeypatch.setattr(entry, "load", lambda: Settings(telegram_token="", owner_id=0,
                                                        github_token="", github_repo=""))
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
        tasks = []

        def create_task(self, coro):
            coro.close()
            self.tasks.append(coro)

    async def no_recover():
        return []

    bot.recover = no_recover
    app = FakeApp()
    asyncio.run(bot._start(app))
    out = capsys.readouterr().out
    assert "Start" in out and "userinfobot" in out
    assert app.tasks  # рабочий цикл всё равно запущен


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
                   agent_cmd=f'"{sys.executable}" "{agent}"', test_cmd="true")
    worker = Worker(cfg, FakeGitHub(remote))
    assert asyncio.run(worker.handle(Task(5, "Add hello"))).ok

    _push_change_to_remote(remote, tmp_path, "обновлено в origin")
    (worker.repo_dir / "README.md").write_text("надкусано прерванным агентом", encoding="utf-8")

    res = asyncio.run(worker.handle(Task(5, "Add hello")))
    assert res.ok, res.error
    assert (worker.repo_dir / "README.md").read_text(encoding="utf-8") == "обновлено в origin"
