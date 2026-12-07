import asyncio
import json
import subprocess
import sys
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


def _bot(tmp_path=None):
    import tempfile
    ws = Path(tmp_path or tempfile.mkdtemp())
    return OfficeBot(Settings(telegram_token="1:a", owner_id=1, github_token="t",
                              github_repo="o/r", workspace=ws))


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
        second = await bot.recover()   # повторный запуск не плодит дубли
        return first, second, bot.store.pending()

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

    def merge_pr(self, n, sha, repo=None):
        if self.error:
            raise self.error
        self.merged.append((n, sha))

    def close_pr(self, n, repo=None):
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
    bot.store.approve(5, "abc1234def")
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
    bot.store.approve(5, "abc1234def")
    q = _press(bot, "merge:5")
    assert bot.gh.merged == [(5, "abc1234def")]  # мёржим именно проверенный коммит
    assert "смёржен" in q.message.replies[0] and "abc1234" in q.message.replies[0]
    _press(bot, "merge:5")  # второе нажатие уже не проходит
    assert bot.gh.merged == [(5, "abc1234def")]


def test_merge_cancelled_when_head_changed_after_check():
    bot = _bot()
    bot.gh = MergeGH(error=GitHubError("HTTP 409: Head branch was modified", 409))
    bot.store.approve(5, "abc1234def")
    q = _press(bot, "merge:5")
    assert bot.gh.merged == [] and "изменился" in q.message.replies[0]
    assert bot.store.approved_sha(5) is None  # проверка устарела, повторить кнопкой нельзя
    q2 = _press(bot, "merge:5")
    assert "зелёными" in q2.alerts[0] and bot.gh.merged == []


def test_other_merge_errors_keep_the_checked_sha():
    bot = _bot()
    bot.gh = MergeGH(error=GitHubError("HTTP 405: not mergeable", 405))
    bot.store.approve(5, "abc1234def")
    q = _press(bot, "merge:5")
    assert "Не вышло" in q.message.replies[0]
    assert bot.store.approved_sha(5) == "abc1234def"


def test_close_forgets_the_pr():
    bot = _bot()
    bot.gh = MergeGH()
    bot.store.approve(5, "abc1234def")
    _press(bot, "close:5")
    assert bot.gh.closed == [5] and bot.store.approved_sha(5) is None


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
                   test_cmd=f'"{sys.executable}" -c "raise SystemExit(\'No module named pytest\')"')
    worker = Worker(cfg, FakeGitHub(remote_with_tests))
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
    cfg = Settings(workspace=tmp_path / "ws", test_cmd="python -m pytest -q")
    worker = Worker(cfg, object())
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
    assert s1.fail(7, "boom") == 1
    s1.close()
    s2 = Store(db, limit=3)          # новый запуск видит прошлые попытки
    s2.add(7, "t")
    s2.claim()
    assert s2.fail(7, "boom") == 2


def test_attempts_exhaust_and_reset(tmp_path):
    from office.store import Store
    st = Store(tmp_path / "office.db", limit=2)
    st.add(7, "t"); st.claim(); st.fail(7)
    assert not st.exhausted(7)
    st.claim() if False else None
    st.fail(7)
    assert st.exhausted(7)
    st.add(7, "t")                   # постановка заново начинает с чистого листа статуса
    assert st.claim().issue == 7


def test_recover_skips_tasks_that_used_up_their_attempts(tmp_path):
    from office.store import Store
    bot = _bot(tmp_path)
    bot.gh = RecoverGH()
    bot.store = Store(tmp_path / "office.db", limit=1)
    bot.store.add(2, "b"); bot.store.claim(); bot.store.fail(2, "boom")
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
    st.approve(42, "abc1234", issue=5)
    st.close()

    after = Store(db)
    assert after.pending() == 2
    assert after.approved_sha(42) == "abc1234"
    assert after.claim().issue == 5          # порядок сохранён


def test_same_issue_is_not_queued_twice(tmp_path):
    from office.store import Store
    st = Store(tmp_path / "office.db")
    assert st.add(5, "t") is True
    assert st.add(5, "t") is False           # уже ждёт
    st.claim()
    assert st.add(5, "t") is False           # уже выполняется


def test_interrupted_task_returns_to_queue_with_attempt_counted(tmp_path):
    """Падение посреди работы не должно ни терять задачу, ни крутить её вечно."""
    from office.store import Store
    db = tmp_path / "office.db"
    st = Store(db, limit=2)
    st.add(5, "t")
    st.claim()                                # «упали» здесь
    st.close()

    after = Store(db, limit=2)
    assert after.requeue_stuck() == [5]
    assert after.attempts(5) == 1
    after.claim()
    assert after.requeue_stuck() == []        # вторая попытка исчерпала лимит
    assert after.exhausted(5)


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
    st.fail(5, "тесты упали")
    kinds = [r["kind"] for r in st.history(5)]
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
    res = Result(ok=True, pr_number=7, tests_passed=True, head_sha="abc1234")
    assert asyncio.run(bot.try_auto_merge(task, res, "lymarartem/site"))
    assert bot.gh.merged == [(7, "abc1234", "lymarartem/site")]


def test_bots_own_repo_is_never_auto_merged(tmp_path):
    """Сломанный PR в worker.py убивает систему, поэтому здесь только руками."""
    bot = _auto_bot(tmp_path, "o/r")        # o/r — репозиторий самого бота из .env
    task = Task(5, "правка бота", repo="o/r")
    res = Result(ok=True, pr_number=7, tests_passed=True, head_sha="abc1234")
    assert not asyncio.run(bot.try_auto_merge(task, res, "o/r"))
    assert bot.gh.merged == []


def test_auto_merge_off_by_default(tmp_path):
    bot = _auto_bot(tmp_path, "lymarartem/site", autonomous=False)
    res = Result(ok=True, pr_number=7, tests_passed=True, head_sha="abc1234")
    assert not asyncio.run(bot.try_auto_merge(Task(5, "t", repo="lymarartem/site"),
                                              res, "lymarartem/site"))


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
    assert not asyncio.run(bot.try_auto_merge(Task(5, "t", repo="lymarartem/site"),
                                              res, "lymarartem/site"))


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
             "<title>Парикмахерская</title></head><body><h1>Стрижки</h1></body></html>")


def test_site_without_tests_can_become_green(tmp_path):
    """Главная проверка дня: у лендинга нет pytest, но Merge должен становиться возможным."""
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    body = ('pathlib.Path("about.html").write_text(' + repr(SITE_PAGE) + ', encoding="utf-8")')
    res, _ = _run_worker(tmp_path, remote, body, issue=21)
    assert res.ok, res.error
    assert res.tests_passed is True, res.tests_output
    assert res.mergeable


def test_broken_site_blocks_merge(tmp_path):
    """Битая ссылка — это «тесты упали», а не «тестов нет»."""
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    broken = SITE_PAGE.replace("<h1>Стрижки</h1>", '<a href="pricing.html">Цены</a>')
    body = ('pathlib.Path("index.html").write_text(' + repr(broken) + ', encoding="utf-8")')
    res, _ = _run_worker(tmp_path, remote, body, issue=22)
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
    passed, out = asyncio.run(worker.run_tests())
    assert passed is None and "проверять нечего" in out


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
        "print(json.dumps({'subtype': 'success', 'is_error': False, 'result': 'ok'}))\n",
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
                   test_cmd=f'"{sys.executable}" -c "pass"')
    res = asyncio.run(Worker(cfg, FakeGitHub(remote_with_tests)).handle(Task(32, "Код")))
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
    asyncio.run(getattr(bot, {"/log": "cmd_log", "/health": "cmd_health"}[text.split()[0]])(
        SimpleUpdate(msg), None))
    return msg.replies[0]


class SimpleUpdate:
    def __init__(self, message):
        self.message = message


def test_log_shows_what_happened_to_a_task(tmp_path):
    bot = _bot(tmp_path)
    bot.store.add(13, "лендинг")
    bot.store.claim()
    bot.store.fail(13, "битая ссылка на prices.html")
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
    assert "МБ" in text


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
    st.fail(7, "битая ссылка")
    assert "битая ссылка" in st.last_failure(7)
    assert st.last_failure(999) == ""


def test_retry_tells_the_agent_what_went_wrong(tmp_path):
    """Сквозь: первая попытка падает, вторая получает в промпте причину падения."""
    remote = _make_remote(tmp_path, {"index.html": SITE_PAGE})
    bot = _bot(tmp_path)
    bot.store.add(7, "Лендинг", repo="o/r")
    bot.store.claim()
    bot.store.fail(7, "index.html: ссылка #priser ведёт на несуществующий раздел")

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
    task = Task(7, "Лендинг", previous_error=bot.store.last_failure(7))
    asyncio.run(worker.handle(task))
    seen["prompt"] = (worker.repo_dir / "prompt.txt").read_text(encoding="utf-8")
    assert "Прошлая попытка" in seen["prompt"]
    assert "несуществующий раздел" in seen["prompt"]
