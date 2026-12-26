"""v50: самообновление сторожем — только безопасный путь, откат при сбое."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

from office import updater as upd
from office.updater import DRAINING, IDLE, VERIFYING, Updater


class Git:
    """Подделка git/pytest: отвечает по таблице, запоминает вызовы."""

    def __init__(self, head="aaa", new="bbb", ancestor=True, dirty="", changed="office/bot.py",
                 tests_rc=0, ff_rc=0, fetch_rc=0):
        self.head, self.new = head, new
        self.ancestor, self.dirty, self.changed = ancestor, dirty, changed
        self.tests_rc, self.ff_rc, self.fetch_rc = tests_rc, ff_rc, fetch_rc
        self.calls = []

    def __call__(self, *args, cwd=None, timeout=0):
        self.calls.append(args)
        a = list(args)
        if a[:2] == ["git", "fetch"]:
            return self.fetch_rc, ""
        if a[:2] == ["git", "rev-parse"]:
            return 0, self.head if a[2] == "HEAD" else self.new
        if a[:3] == ["git", "merge-base", "--is-ancestor"]:
            return (0 if self.ancestor else 1), ""
        if a[:2] == ["git", "status"]:
            return 0, self.dirty
        if a[:3] == ["git", "diff", "--name-only"]:
            return 0, self.changed
        if a[:2] == ["git", "show"]:
            return 0, 'VERSION = "v99"' if self.new in a[2] else 'VERSION = "v50"'
        if "pytest" in a:
            return self.tests_rc, "5 passed" if self.tests_rc == 0 else "1 failed"
        if a[:3] == ["git", "merge", "--ff-only"]:
            if self.ff_rc == 0:
                self.head = a[3]
            return self.ff_rc, "" if self.ff_rc == 0 else "not possible"
        if a[:3] == ["git", "reset", "--keep"]:
            self.head = a[3]
            return 0, ""
        return 0, ""


class World:
    def __init__(self, tmp_path, git=None, ci=True):
        self.git = git or Git()
        self.running, self.started, self.said, self.t = True, 0, [], 1000.0
        self.alive_after = None  # с какого момента новая версия отмечается
        self.u = Updater(repo=tmp_path, workspace=tmp_path, run=self.git,
                         ci_green=lambda sha: ci, bot_running=lambda: self.running,
                         start_bot=self.start, tell=self.said.append,
                         fresh_since=self.fresh, clock=lambda: self.t)

    def start(self):
        self.started += 1
        self.running = True

    def fresh(self, since):
        return self.alive_after is not None and self.t >= self.alive_after


def test_full_happy_path(tmp_path):
    w = World(tmp_path)
    assert w.u.step() == DRAINING
    assert upd.update_requested(tmp_path), "бота просим выйти файлом, а не убиваем"
    assert "Ставлю v99" in w.said[-1]
    assert w.u.step() == DRAINING  # бот ещё доделывает
    w.running = False               # бот вышел сам
    assert w.u.step() == VERIFYING
    assert w.git.head == "bbb" and w.started == 1
    assert not upd.update_requested(tmp_path)
    w.alive_after = w.t
    assert w.u.step() == IDLE
    assert "Обновился до v99" in w.said[-1]


def test_rollback_when_new_version_dies(tmp_path):
    w = World(tmp_path)
    w.u.step()
    w.running = False
    w.u.step()
    w.running = False               # новая версия упала сразу
    w.t += upd.VERIFY_WITHIN + 1
    assert w.u.step() == IDLE
    assert w.git.head == "aaa" and w.started == 2
    assert "откатился" in w.said[-1]
    assert "bbb" in w.u.rejected, "тот же коммит второй раз не ставим"


def test_silent_but_alive_new_version_is_not_killed(tmp_path):
    w = World(tmp_path)
    w.u.step()
    w.running = False
    w.u.step()
    w.t += upd.VERIFY_WITHIN + 1    # процесс жив (running=True после start), но молчит
    w.u.step()
    assert w.git.head == "bbb" and w.started == 1 and "Сам не трогаю" in w.said[-1]


def test_red_ci_waits_without_rejecting(tmp_path):
    w = World(tmp_path, ci=False)
    assert w.u.step() == IDLE and not w.said and "bbb" not in w.u.rejected


def test_failing_tests_reject(tmp_path):
    w = World(tmp_path, Git(tests_rc=1))
    assert w.u.step() == IDLE
    assert "тесты" in w.said[-1] and not upd.update_requested(tmp_path)


def test_unsafe_trees_are_never_touched(tmp_path):
    for git, word in ((Git(dirty=" M office/bot.py"), "несохранённые"),
                      (Git(ancestor=False), "ручной git pull"),
                      (Git(changed="requirements.txt\noffice/bot.py"), "зависимости")):
        w = World(tmp_path, git)
        assert w.u.step() == IDLE and word in w.said[-1]
        assert not any(c[:2] == ("git", "merge") for c in git.calls)


def test_nothing_new_is_quiet_and_rate_limited(tmp_path):
    w = World(tmp_path, Git(new="aaa"))
    assert w.u.step() == IDLE and not w.said
    n = len(w.git.calls)
    w.u.step()
    assert len(w.git.calls) == n, "чаще раза в UPDATE_EVERY в git не ходим"


def test_drain_timeout_cancels(tmp_path):
    w = World(tmp_path)
    w.u.step()
    w.t += upd.DRAIN_LIMIT + 1
    assert w.u.step() == IDLE
    assert not upd.update_requested(tmp_path) and "отменено" in w.said[-1]


def test_disable_flag(monkeypatch):
    monkeypatch.setenv("AUTO_UPDATE", "0")
    assert not upd.enabled()
    monkeypatch.setenv("AUTO_UPDATE", "1")
    assert upd.enabled()


# --- бот: выходит сам, когда свободен ----------------------------------------

def test_bot_stops_itself_when_idle_and_update_requested(tmp_path):
    from office.bot import OfficeBot
    from office.config import Settings
    bot = OfficeBot(Settings(telegram_token="1:a", owner_id=1, github_token="t",
                             github_repo="o/r", workspace=tmp_path, daily_limit_usd=0))
    bot.poll_interval = 0
    bot._last_beat = 0.0  # как в _loop
    upd.request_path(tmp_path).write_text("bbb", encoding="utf-8")
    stopped = []
    app = SimpleNamespace(stop_running=lambda: stopped.append(1),
                          bot=SimpleNamespace())
    bot.running = {"x": (None, object())}   # задача ещё идёт
    asyncio.run(bot._tick(app))
    assert stopped == []
    bot.running = {}
    asyncio.run(bot._tick(app))
    assert stopped == [1]


# --- сторож: пока идёт обновление, «бота нет» — не авария ---------------------

def test_watchdog_does_not_restart_while_updating(tmp_path):
    from office.config import Settings
    from office.watchdog import Watchdog
    cfg = Settings(telegram_token="1:a", owner_id=1, github_token="t",
                   github_repo="o/r", workspace=tmp_path)
    busy = SimpleNamespace(step=lambda: DRAINING, busy=True)
    dog = Watchdog(cfg, updater=busy)
    dog.restart = lambda now=None: (_ for _ in ()).throw(AssertionError("не должен"))
    assert dog.step() == "updating"


# --- настоящий git: команды и порядок шагов верные ---------------------------

def test_real_git_fast_forward_and_rollback(tmp_path):
    import os
    import shutil
    import stat
    import subprocess
    import sys
    import pytest
    if shutil.which("git") is None or sys.platform == "win32":
        pytest.skip("нужен git и POSIX-шим вместо pytest")

    def g(*a, cwd):
        subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)
    origin, repo, ws = tmp_path / "origin.git", tmp_path / "bot", tmp_path / "ws"
    ws.mkdir()
    g("init", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    g("clone", str(origin), str(repo), cwd=tmp_path)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        g("config", k, v, cwd=repo)
    (repo / "office").mkdir()
    (repo / "office" / "version.py").write_text('VERSION = "v1"\n', encoding="utf-8")
    g("add", ".", cwd=repo); g("commit", "-m", "v1", cwd=repo); g("push", "origin", "main", cwd=repo)
    old = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                         text=True).stdout.strip()
    # новый коммит в origin от «другого» клона
    other = tmp_path / "other"
    g("clone", str(origin), str(other), cwd=tmp_path)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        g("config", k, v, cwd=other)
    (other / "office" / "version.py").write_text('VERSION = "v2"\n', encoding="utf-8")
    g("commit", "-am", "v2", cwd=other); g("push", "origin", "main", cwd=other)

    shim = tmp_path / "fakepy"
    shim.write_text("#!/bin/sh\necho '3 passed'\nexit 0\n", encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    state = {"running": True, "started": 0}
    said = []
    u = Updater(repo=repo, workspace=ws, run=upd.git_runner(repo), ci_green=lambda s: True,
                bot_running=lambda: state["running"],
                start_bot=lambda: state.update(started=state["started"] + 1),
                tell=said.append, fresh_since=lambda s: False, python=str(shim))
    assert u.step() == DRAINING, said
    assert "Ставлю v2" in said[-1]
    assert not (ws / "update-wt").exists(), "копия для тестов убрана"
    state["running"] = False
    assert u.step() == VERIFYING
    assert (repo / "office" / "version.py").read_text().strip() == 'VERSION = "v2"'
    u.since -= upd.VERIFY_WITHIN + 1
    assert u.step() == IDLE                      # не отметилась — откат
    assert (repo / "office" / "version.py").read_text().strip() == 'VERSION = "v1"'
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True).stdout.strip()
    assert head == old and "откатился на v1" in said[-1]
