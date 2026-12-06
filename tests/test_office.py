import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from office.bot import format_result, parse_task_text
from office.config import Settings
from office.worker import Result, Task, Worker, agent_args, build_prompt, parse_agent_output, redact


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
prompt = sys.stdin.read()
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


@pytest.fixture
def remote(tmp_path):
    seed, bare = tmp_path / "seed", tmp_path / "remote.git"
    seed.mkdir()
    _git("init", "-q", "-b", "main", cwd=seed)
    (seed / "README.md").write_text("demo")
    _git("add", ".", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=seed)
    _git("clone", "-q", "--bare", str(seed), str(bare), cwd=tmp_path)
    return bare


def test_worker_end_to_end(tmp_path, remote):
    agent = tmp_path / "fake_agent.py"
    agent.write_text(FAKE_AGENT)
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


def test_worker_reports_no_changes(tmp_path, remote):
    agent = tmp_path / "lazy.py"
    agent.write_text('import json; print(json.dumps({"subtype":"success","result":"ok"}))')
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"')
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(Task(6, "Nothing")))
    assert not res.ok and "ничего не изменил" in res.error


def test_bot_builds_without_network():
    from office.bot import OfficeBot
    cfg = Settings(telegram_token="123:abc", owner_id=1, github_token="t", github_repo="o/r")
    app = OfficeBot(cfg).build()
    assert len(app.handlers[0]) == 4


def test_missing_settings_listed():
    assert set(Settings(telegram_token="", owner_id=0, github_token="",
                        github_repo="").missing()) == {
        "TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID", "GITHUB_TOKEN", "GITHUB_REPO"}
