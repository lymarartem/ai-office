"""v51: git в самообновлении никогда не ждёт ввода с клавиатуры."""
import subprocess

from office import updater


def test_git_runner_never_waits_for_input(tmp_path, monkeypatch):
    seen = {}

    def fake_run(args, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(updater.subprocess, "run", fake_run)
    updater.git_runner(tmp_path)("git", "fetch")
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["env"]["GIT_ASK_YESNO"] == "false"
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"
