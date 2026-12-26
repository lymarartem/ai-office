"""v46: токен не лежит в рабочей копии, досмотр знает больше ключей.

Ключи здесь поддельные и собираются из кусков, чтобы сканеры не ругались на файл.
"""
import asyncio
import base64
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from office import secrets, testcount
from office import worker as worker_mod
from office.bot import OfficeBot
from office.config import Settings
from office.github import GitHub
from office.worker import Task, Worker, tests_failed_to_start as not_started

TOKEN = "gh" + "p_" + "A1" * 18


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def _settings(tmp_path, **kw):
    return Settings(telegram_token="t", owner_id=1, github_token=TOKEN,
                    github_repo="o/r", workspace=tmp_path / "ws", **kw)


@pytest.fixture
def remote(tmp_path):
    src = tmp_path / "remote"
    src.mkdir()
    _git(src, "init", "-q", "-b", "main")
    (src / "a.txt").write_text("a", encoding="utf-8")
    _git(src, "add", ".")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return src


class LocalGH(GitHub):
    """Настоящий адрес проверяем отдельно; клонируем с диска."""

    def __init__(self, path):
        super().__init__(TOKEN, "o/r")
        self.path = path

    def clone_url(self, token, repo=None):
        assert token not in super().clone_url(token, repo)
        return str(self.path)


def test_clone_url_carries_no_credentials():
    assert GitHub(TOKEN, "o/r").clone_url(TOKEN, "o/x") == "https://github.com/o/x.git"


def _prepare(tmp_path, remote):
    w = Worker(_settings(tmp_path), LocalGH(remote))
    w.repo_dir = w.dir_for("o/r")
    w.repo_dir.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(w.prepare_repo(Task(1, "t", repo="o/r", base_branch="main")))
    return w


def _files_with_token(repo):
    needles = (TOKEN.encode(), base64.b64encode(f"x-access-token:{TOKEN}".encode()))
    return [p for p in (repo / ".git").rglob("*")
            if p.is_file() and any(n in p.read_bytes() for n in needles)]


def test_token_is_not_written_to_the_clone(tmp_path, remote):
    assert _files_with_token(_prepare(tmp_path, remote).repo_dir) == []


def test_old_clone_is_scrubbed(tmp_path, remote):
    """Клон, сделанный до v46, хранит токен в адресе origin."""
    w = _prepare(tmp_path, remote)
    _git(w.repo_dir, "remote", "set-url", "origin",
         f"https://x-access-token:{TOKEN}@github.com/o/r.git")
    assert _files_with_token(w.repo_dir)
    real = w._run

    async def offline(*args, **kw):  # в сеть не ходим, остальное git делает сам
        return (0, "") if args[:2] == ("git", "fetch") else await real(*args, **kw)

    w._run = offline
    asyncio.run(w.prepare_repo(Task(1, "t", repo="o/r", base_branch="main")))
    assert _files_with_token(w.repo_dir) == []
    assert _git(w.repo_dir, "remote", "get-url", "origin").strip() \
        == "https://github.com/o/r.git"


@pytest.fixture
def server(monkeypatch):
    """HTTP-сервер вместо GitHub: запоминает, с чем пришёл git."""
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/", seen
    srv.shutdown()
    srv.server_close()


def test_git_sends_the_token_only_to_its_host(tmp_path, monkeypatch, server):
    url, seen = server
    w = Worker(_settings(tmp_path), GitHub(TOKEN, "o/r"))

    def fetch():
        asyncio.run(w._run("git", "clone", url + "o/r.git", str(tmp_path / "x"),
                           cwd=tmp_path, check=False))

    fetch()  # хост чужой: заголовка быть не должно
    assert seen and set(seen) == {None}
    seen.clear()
    monkeypatch.setattr(worker_mod, "GIT_HOST", url)
    fetch()
    kind, value = seen[0].split()
    assert kind == "Basic"
    assert base64.b64decode(value).decode() == f"x-access-token:{TOKEN}"


def test_hooks_do_not_run_with_the_token(tmp_path, remote):
    """Хук в .git мог оставить код, который агент запускал как тесты."""
    w = _prepare(tmp_path, remote)
    hook = w.repo_dir / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho ran > hook-ran\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    asyncio.run(w._run("git", "push", "origin", "HEAD:refs/heads/x"))
    assert not (w.repo_dir / "hook-ran").exists()
    _git(w.repo_dir, "push", "origin", "HEAD:refs/heads/y")
    assert (w.repo_dir / "hook-ran").exists(), "хук нерабочий, тест ничего не проверил"


def test_agent_command_gets_no_git_credentials(tmp_path):
    import sys
    w = Worker(_settings(tmp_path), GitHub(TOKEN, "o/r"))
    _, out = asyncio.run(w._run(sys.executable, "-c", "import os; print(sorted(os.environ))",
                                cwd=tmp_path))
    assert "GIT_CONFIG" not in out


def test_git_auth_env_has_no_empty_values(tmp_path):
    """Пустая переменная на Windows может пропасть, и git упадёт на каждой задаче."""
    assert all(worker_mod.git_auth_env(TOKEN, tmp_path).values())
    assert worker_mod.git_auth_env("", tmp_path) == {}


# --- досмотр -----------------------------------------------------------------

@pytest.mark.parametrize("key,label", [
    ("sk-" + "or-v1-" + "a1b2c3d4" * 8, "OpenRouter"),
    ("sk-" + "proj-" + "Ab1_x-Yz9" * 12, "OpenAI"),
])
def test_new_key_formats_are_caught(tmp_path, key, label):
    (tmp_path / "a.py").write_text(f'K = "{key}"', encoding="utf-8")
    assert label in secrets.scan_path(tmp_path / "a.py", "a.py")[0]
    assert key not in secrets.redact(f"ошибка: {key}")


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8"])
def test_key_is_found_in_any_encoding_and_far_from_the_start(tmp_path, encoding):
    text = "x\n" * 400_000 + TOKEN
    (tmp_path / "a.txt").write_bytes(text.encode(encoding))
    assert secrets.scan_path(tmp_path / "a.txt", "a.txt")


def test_binary_files_are_still_skipped(tmp_path):
    (tmp_path / "a.png").write_bytes(b"\x89PNG\x00\x00" + TOKEN.encode())
    assert secrets.scan_path(tmp_path / "a.png", "a.png") == []


def test_env_variants_are_refused_but_samples_are_not(tmp_path):
    for name, refused in ((".env.staging", True), (".ENV", True),
                          (".env.example", False), (".env.sample", False)):
        (tmp_path / name).write_text("A=", encoding="utf-8")
        assert bool(secrets.scan_path(tmp_path / name, name)) is refused, name


# --- красные тесты и незапущенные ----------------------------------------------

@pytest.mark.parametrize("out", [
    "E  assert 404 page not found\n==== 1 failed, 41 passed in 1.20s ====",
    "FileNotFoundError: [Errno 2]\n5 failed in 0.31s",
    "page not found\nTests:       2 failed, 10 passed, 12 total",
    "not found\n  3 failing",
    "not found\n# pass 4\n# fail 1",
    "not found\nℹ pass 4\nℹ fail 1",
    "not found\ntest result: FAILED. 3 passed; 1 failed;",
    "--- FAIL: TestPage (0.00s)\n    page not found",
])
def test_failed_run_is_not_called_unstarted(out):
    assert testcount.has_verdict(out)
    assert not not_started(out)


@pytest.mark.parametrize("out", [
    "sh: 1: jest: not found", "/bin/python: No module named pytest",
    "build failed: command not found", "not found\n# pass 0\n# fail 0",
])
def test_broken_environment_is_still_recognised(out):
    assert not_started(out)


# --- PR ищем в репозитории задачи ------------------------------------------------

def test_open_pr_is_looked_up_in_the_given_repo(monkeypatch):
    gh, asked = GitHub(TOKEN, "o/r"), []
    monkeypatch.setattr(gh, "_call", lambda *a, **kw: asked.append(
        (kw["repo"], kw["params"]["head"])) or [])
    gh.has_open_pr("other/site:agent/issue-1")
    gh.has_open_pr("agent/issue-1")
    assert asked == [("other/site", "other:agent/issue-1"), ("o/r", "o:agent/issue-1")]


def test_recover_asks_the_active_project(tmp_path, monkeypatch):
    bot, asked = OfficeBot(_settings(tmp_path)), []
    monkeypatch.setattr(bot, "current_project", lambda: ("other/site", "main", False))
    monkeypatch.setattr(bot.gh, "open_agent_issues",
                        lambda *a, **kw: [{"number": 7, "title": "t", "body": ""}])
    monkeypatch.setattr(bot.gh, "has_open_pr",
                        lambda branch: asked.append(branch) or True)
    assert asyncio.run(bot.recover()) == []
    assert asked == ["other/site:agent/issue-7"]
