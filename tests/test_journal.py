"""Память проекта (журнал) и версия сборки в /health."""
import asyncio
import re
from datetime import datetime

from office import journal, version
from office.worker import Result, Task, build_prompt
from test_office import Msg, SimpleUpdate, _bot, _registered_commands, _say

WHEN = datetime(2026, 12, 16, 23, 50)


def _done(**kw):
    base = dict(ok=True, pr_number=15, pr_url="https://github.com/o/r/pull/15",
                tests_passed=True, tests_ran=53, summary="Перенёс первый экран.")
    base.update(kw)
    return Result(**base)


# --- версия сборки -----------------------------------------------------------

def test_fingerprint_ignores_line_endings(tmp_path):
    """Один код на Windows (CRLF) и в Linux (LF) — один отпечаток."""
    lf, crlf = tmp_path / "lf", tmp_path / "crlf"
    for folder, nl in ((lf, "\n"), (crlf, "\r\n")):
        (folder / "sub").mkdir(parents=True)
        (folder / "a.py").write_bytes(f"x = 1{nl}y = 2{nl}".encode())
        (folder / "sub" / "b.py").write_bytes(f"z = 3{nl}".encode())
    assert version.fingerprint(lf) == version.fingerprint(crlf)


def test_fingerprint_changes_when_code_changes(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    before = version.fingerprint(tmp_path)
    (tmp_path / "a.py").write_text("x = 2\n")
    assert version.fingerprint(tmp_path) != before


def test_health_shows_the_build(tmp_path):
    text = _say(_bot(tmp_path), "/health")
    assert re.search(r"Сборка: v\d+ · [0-9a-f]{10}", text), text


# --- журнал ------------------------------------------------------------------

def test_entry_has_outcome_tests_and_pr():
    text = journal.entry(Task(15, "Первый экран"), _done(), when=WHEN)
    assert text.startswith("## 2026-12-16 23:50 · #15 Первый экран")
    assert "готово, PR открыт" in text and "прошли (53)" in text
    assert "https://github.com/o/r/pull/15" in text


def test_entry_keeps_what_was_left_open():
    res = _done(ok=False, pr_number=None, pr_url="", tests_passed=False,
                error="git push отклонён", unmet=["390px не проверено"])
    text = journal.entry(Task(7, "t"), res, when=WHEN)
    assert "не вышло" in text and "упали" in text
    assert "390px не проверено" in text and "git push отклонён" in text


def test_entry_strips_secrets(monkeypatch):
    secret = "ghp_" + "A" * 36
    monkeypatch.setenv("GITHUB_TOKEN", secret)
    text = journal.entry(Task(1, "t"), _done(summary=f"токен {secret} в логе"), when=WHEN)
    assert secret not in text


def test_entry_clips_a_long_agent_report():
    text = journal.entry(Task(1, "t"), _done(summary="слово " * 1000), when=WHEN)
    assert len(text) < 1500


def test_record_appends_and_tail_returns_newest(tmp_path):
    for n in range(1, 8):
        assert journal.record(tmp_path, "o/r", Task(n, f"задача {n}"), _done(), when=WHEN)
    picked = journal.tail(tmp_path, "o/r", 3)
    assert [p.split("·")[1].split()[0] for p in picked] == ["#5", "#6", "#7"]
    assert journal.path_for(tmp_path, "o/r").name == "o__r.md"


def test_projects_have_separate_journals(tmp_path):
    journal.record(tmp_path, "o/site", Task(1, "сайт"), _done(), when=WHEN)
    journal.record(tmp_path, "o/bot", Task(2, "бот"), _done(), when=WHEN)
    assert "сайт" in journal.tail(tmp_path, "o/site", 5)[0]
    assert all("сайт" not in p for p in journal.tail(tmp_path, "o/bot", 5))


def test_record_never_raises(tmp_path):
    blocker = tmp_path / "ws"
    blocker.write_text("файл на месте папки", encoding="utf-8")
    assert journal.record(blocker, "o/r", Task(1, "t"), _done()) is False


def test_repo_name_cannot_escape_the_journal_folder(tmp_path):
    path = journal.path_for(tmp_path, "../../etc")
    assert path.parent == tmp_path / journal.FOLDER


def test_memory_block_is_empty_without_journal(tmp_path):
    assert journal.memory_block(tmp_path, "o/r") == ""


def test_memory_block_respects_the_size_limit(tmp_path):
    for n in range(1, 30):
        journal.record(tmp_path, "o/r", Task(n, "t"), _done(summary="x" * 600), when=WHEN)
    block = journal.memory_block(tmp_path, "o/r")
    assert block and len(block) < journal.PROMPT_LIMIT + 600
    assert "#29" in block and "#1 " not in block


def test_memory_goes_into_the_prompt_as_reference_not_orders(tmp_path):
    journal.record(tmp_path, "o/r", Task(8, "Тёмная тема"), _done(), when=WHEN)
    prompt = build_prompt(Task(9, "Шапка"), memory=journal.memory_block(tmp_path, "o/r"))
    assert "#8 Тёмная тема" in prompt and "справка" in prompt
    # память идёт после задачи и до правил
    assert prompt.index("Шапка") < prompt.index("#8 Тёмная тема") < prompt.index("Правила:")


def test_prompt_without_memory_is_unchanged():
    task = Task(9, "Шапка", "тело")
    assert build_prompt(task) == build_prompt(task, memory="")


# --- команда /journal ----------------------------------------------------------

def _journal(bot):
    msg = Msg("/journal")
    asyncio.run(bot.cmd_journal(SimpleUpdate(msg), None))
    return msg.replies[0]


def test_journal_command_is_registered(tmp_path):
    assert "journal" in _registered_commands(_bot(tmp_path).build())


def test_journal_command_is_honest_when_empty(tmp_path):
    assert "пусто" in _journal(_bot(tmp_path))


def test_journal_command_shows_recent_entries(tmp_path):
    bot = _bot(tmp_path)
    repo, _, _ = bot.current_project()
    journal.record(bot.cfg.workspace, repo, Task(14, "Первый экран"), _done(), when=WHEN)
    text = _journal(bot)
    assert "#14 Первый экран" in text and "PR" in text


def test_journal_command_fits_a_telegram_message(tmp_path):
    bot = _bot(tmp_path)
    repo, _, _ = bot.current_project()
    for n in range(1, 10):
        journal.record(bot.cfg.workspace, repo, Task(n, "t" * 100),
                       _done(summary="y" * 600, warnings=["w" * 200] * 5), when=WHEN)
    assert len(_journal(bot)) <= 4000


# --- целиком через воркер -------------------------------------------------------

def test_worker_records_the_task_and_feeds_it_to_the_next_one(tmp_path):
    """Первая задача оставляет заметку, агент второй задачи видит её в промпте."""
    import sys

    from office.config import Settings
    from office.worker import Worker
    from test_office import FakeGitHub, _make_remote

    remote = _make_remote(tmp_path, {"app.py": "x = 1\n"})
    seen = tmp_path / "prompt.txt"
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(seen)!r}).write_text(sys.stdin.buffer.read().decode('utf-8'),"
        " encoding='utf-8')\n"
        "p = pathlib.Path('app.py'); p.write_text(p.read_text() + 'y = 2\\n')\n"
        'print(json.dumps({"subtype": "success", "is_error": False, "result": "сделал"}))\n',
        encoding="utf-8")
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{agent}"')
    noop = f'"{sys.executable}" -c "pass"'
    worker = Worker(cfg, FakeGitHub(remote), lambda repo: noop)

    asyncio.run(worker.handle(Task(21, "Первая задача")))
    assert "#21 Первая задача" in journal.tail(cfg.workspace, "o/r", 5)[-1]
    assert "Журнал проекта" not in seen.read_text(encoding="utf-8")

    asyncio.run(worker.handle(Task(22, "Вторая задача")))
    second = seen.read_text(encoding="utf-8")
    assert "#21 Первая задача" in second and "#22" not in second.split("Правила:")[0].split(
        "Журнал проекта")[1]
    assert [p.split("·")[1].split()[0] for p in journal.tail(cfg.workspace, "o/r", 5)] == [
        "#21", "#22"]
