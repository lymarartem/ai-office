"""Замечания Вовы к v26 (P0-01, P0-02, P1-01…04): каждое свойство ломается отдельным тестом."""
import asyncio
import sys

import pytest

from office import proctree, webcheck
from office.config import Settings
from office.worker import (CLEANUP_UNKNOWN_MESSAGE, KILL_WAIT, Result, Task, Worker)
from tests.test_office import (FakeGitHub, _agent, _auto_bot, _bot, _design_run, _make_remote,
                               clean_site, WORK, POLISH)  # noqa: F401


# --- P0-01: ответ CloseHandle проверяется ----------------------------------

class FakeKernel:
    def __init__(self, results, last_error=0):
        self.results, self.calls, self.last_error = list(results), [], last_error

    def CloseHandle(self, handle):
        self.calls.append(handle)
        return self.results.pop(0)


@pytest.fixture
def error_code(monkeypatch):
    def set_code(code):
        monkeypatch.setattr(proctree, "_last_error", lambda kernel: code)
    return set_code


def test_failed_close_keeps_the_handle_for_a_retry(error_code):
    error_code(5)  # отказано в доступе: ручка настоящая, закрыть не вышло
    k = FakeKernel([0, 1])
    job = proctree._Job(1234, k)
    assert job.close() is False and job.handle == 1234
    assert job.close() is True and job.handle is None
    assert k.calls == [1234, 1234]


def test_invalid_handle_is_dropped_and_never_reused(error_code):
    error_code(proctree.ERROR_INVALID_HANDLE)
    k = FakeKernel([0])
    job = proctree._Job(1234, k)
    assert job.close() is False and job.handle is None
    assert job.close() is True and k.calls == [1234], "закрывали числом, которое ядро не признаёт"


def test_successful_close_is_closed_once():
    k = FakeKernel([1])
    job = proctree._Job(7, k)
    assert job.close() is True and job.close() is True
    assert k.calls == [7]


def test_tree_keeps_its_job_until_the_kernel_confirms_the_close(error_code):
    error_code(5)
    tree = proctree.ProcessTree.__new__(proctree.ProcessTree)
    tree.watch = None
    tree.job = proctree._Job(9, FakeKernel([0, 1]))
    assert tree.close() is False and tree.job is not None
    assert tree.close() is True and tree.job is None


# --- P0-02 и P1-01: неподтверждённая очистка держит замок ------------------

SLEEPER = "import time; time.sleep(30)"


def _unconfirmed_worker(tmp_path, monkeypatch, kill_result=False):
    remote = _make_remote(tmp_path, {"app.py": "x = 1\n"})
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{_agent(tmp_path, SLEEPER)}"',
                   agent_timeout=2)
    state = {"kill": kill_result, "closed": []}

    def kill(self):
        self._kill_group()
        return state["kill"]

    real_close = proctree.ProcessTree.close

    def close(self):
        state["closed"].append(self)
        return real_close(self)

    monkeypatch.setattr(proctree.ProcessTree, "kill", kill)
    monkeypatch.setattr(proctree.ProcessTree, "close", close)
    return Worker(cfg, FakeGitHub(remote)), state


def test_unconfirmed_tree_is_kept_open_and_blocks_the_next_run(tmp_path, monkeypatch):
    w, state = _unconfirmed_worker(tmp_path, monkeypatch)
    first = asyncio.run(w.handle(Task(50, "долгая")))
    assert any("подтвердить не удалось" in x for x in first.warnings)
    assert w.cleanup_unknown, "неподтверждённое дерево потеряно"
    assert w._orphans[0] not in state["closed"], "дерево закрыли, хотя пустоту не подтвердили"
    second = asyncio.run(w.handle(Task(51, "другая")))
    assert not second.ok and second.error == CLEANUP_UNKNOWN_MESSAGE
    assert "Агент" not in "".join(second.log), "новый агент всё же стартовал"


def test_planner_and_reviewer_are_blocked_too(tmp_path, monkeypatch):
    w, _ = _unconfirmed_worker(tmp_path, monkeypatch)
    asyncio.run(w.handle(Task(50, "долгая")))
    proposals, why = asyncio.run(w.plan("сделай сайт", "o/r"))
    assert proposals == [] and why == CLEANUP_UNKNOWN_MESSAGE
    assert asyncio.run(w.review(Task(50, "долгая"))) is None


def test_reviewer_agent_is_not_started_while_cleanup_is_unknown(tmp_path):
    """Дойти до запуска агента ревью могло: diff есть, замок свободен. Не запускаем."""
    from types import SimpleNamespace
    w = Worker(Settings(github_token="t", github_repo="o/r", workspace=tmp_path / "ws"),
               FakeGitHub(tmp_path))
    w._orphans = [SimpleNamespace(kill=lambda: False, close=lambda: False)]
    started = []

    async def fake_run(*args, **kw):
        if args[0] == "git":
            return 0, "diff --git a/x b/x\n+строка"
        started.append(args)
        return 0, ""

    async def changed(base):
        return [("M", "x")]

    w._run, w.changed_files = fake_run, changed
    assert asyncio.run(w.review(Task(5, "t", base_branch="main"))) is None
    assert started == [], "агент ревью запущен при неподтверждённой очистке"


def test_repeated_cleanup_unlocks_only_when_confirmed(tmp_path, monkeypatch):
    w, state = _unconfirmed_worker(tmp_path, monkeypatch)
    asyncio.run(w.handle(Task(50, "долгая")))
    assert w.clear_orphans() == 1 and w.cleanup_unknown, "без подтверждения замок снят"
    state["kill"] = True
    assert w.clear_orphans() == 0 and not w.cleanup_unknown
    w.refuse_if_cleanup_unknown()  # больше не бросает


def test_cancel_with_unconfirmed_kill_keeps_the_tree_and_blocks(tmp_path):
    from types import SimpleNamespace
    w = Worker(Settings(github_token="t", github_repo="o/r", workspace=tmp_path / "ws"),
               FakeGitHub(tmp_path))
    tree = SimpleNamespace(kill=lambda: False, close=lambda: True)
    w._proc, w._tree = SimpleNamespace(returncode=None), tree
    assert w.cancel() is True
    assert w.kill_unconfirmed and w.cleanup_unknown and w._orphans == [tree]


def test_clear_orphans_keeps_a_tree_whose_handle_would_not_close(tmp_path):
    from types import SimpleNamespace
    w = Worker(Settings(github_token="t", github_repo="o/r", workspace=tmp_path / "ws"),
               FakeGitHub(tmp_path))
    tree = SimpleNamespace(kill=lambda: True, close=lambda: False)
    w._orphans = [tree]
    assert w.clear_orphans() == 1 and w.cleanup_unknown, "ручка не закрыта, а замок снят"


def test_a_tree_whose_close_failed_still_blocks(tmp_path, monkeypatch):
    w, _ = _unconfirmed_worker(tmp_path, monkeypatch, kill_result=True)
    monkeypatch.setattr(proctree.ProcessTree, "close", lambda self: False)
    asyncio.run(w.handle(Task(50, "долгая")))
    assert w.cleanup_unknown, "ручка не закрылась, а замка нет"


def test_bot_does_not_claim_a_task_while_cleanup_is_unknown(tmp_path):
    bot = _bot(tmp_path)

    class Stuck:
        cleanup_unknown = True
        cleared = 0

        def clear_orphans(self):
            Stuck.cleared += 1
            return 1

    class App:
        sent = []

        class bot:  # noqa: N801
            @staticmethod
            async def send_message(chat, text, **kw):
                App.sent.append(text)

    bot.workers = [Stuck()]
    bot._last_beat = 1e18  # отметку о жизни этот тест не проверяет
    bot.poll_interval = 0.001
    bot.store.add(4, "t", "", "o/site", "main")
    for _ in range(3):
        asyncio.run(bot._tick(App))
    assert bot.store.pending() == 1 and bot.store.attempts("o/site", 4) == 0, "задачу взяли"
    assert Stuck.cleared == 3, "повторное снятие не пробовали"
    assert App.sent == [CLEANUP_UNKNOWN_MESSAGE], "владельцу сказали не один раз"


def test_wait_after_a_timeout_is_bounded(tmp_path, monkeypatch):
    """Процесс не выходит и после снятия дерева: ждём не вечно, а получаем UNKNOWN."""
    import office.worker as worker_module

    class Hung:
        pid, returncode = 1, None

        async def communicate(self, data=None):
            await asyncio.sleep(60)

        async def wait(self):
            await asyncio.sleep(60)

    class Tree:
        def __init__(self, proc): pass
        def kill(self): return True
        def close(self): return True
        def peak_bytes(self): return None

    async def fake_exec(*a, **k):
        return Hung()

    monkeypatch.setattr(worker_module.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(worker_module, "ProcessTree", Tree)
    monkeypatch.setattr(worker_module, "KILL_WAIT", 0.2)
    w = Worker(Settings(github_token="t", github_repo="o/r", workspace=tmp_path / "ws"),
               FakeGitHub(tmp_path))

    async def go():
        with pytest.raises(RuntimeError, match="Таймаут"):
            await asyncio.wait_for(w._run("x", cwd=tmp_path, timeout=0.1), timeout=5)

    asyncio.run(go())
    assert w.kill_unconfirmed and w.cleanup_unknown


def test_kill_wait_is_a_finite_number():
    assert 0 < KILL_WAIT <= 60


# --- P1-02: откат самокритики подтверждается --------------------------------

def _break_second_test_run(monkeypatch):
    real = Worker.run_tests
    calls = {"n": 0}

    async def run_tests(self, repo=""):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("упали после правок агента")
        return await real(self, repo)

    monkeypatch.setattr(Worker, "run_tests", run_tests)


def test_exception_after_edits_restores_the_checked_tree(tmp_path, clean_site, monkeypatch):
    _break_second_test_run(monkeypatch)
    res, show, _ = _design_run(tmp_path, clean_site, monkeypatch, WORK, POLISH)
    assert res.ok, res.error
    assert show("agent/issue-60:note.txt") == "первый вариант", "правки агента остались в PR"
    assert res.rollback_unconfirmed is False


def test_failed_restore_after_an_exception_blocks_merge(tmp_path, clean_site, monkeypatch):
    _break_second_test_run(monkeypatch)

    async def broken(self, tree):
        raise RuntimeError("git read-tree упал")

    monkeypatch.setattr(Worker, "_restore_tree", broken)
    res, _, _ = _design_run(tmp_path, clean_site, monkeypatch, WORK, POLISH)
    assert res.rollback_unconfirmed and not res.mergeable
    assert any("Откат правок самокритики не подтверждён" in w for w in res.warnings)


def test_restore_that_silently_does_nothing_is_caught_by_the_check(tmp_path, clean_site,
                                                                   monkeypatch):
    """Откат «прошёл», но дерево не то: сверка с снимком обязана это увидеть."""
    _break_second_test_run(monkeypatch)

    async def noop(self, tree):
        return None

    monkeypatch.setattr(Worker, "_restore_tree", noop)
    res, _, _ = _design_run(tmp_path, clean_site, monkeypatch, WORK, POLISH)
    assert res.rollback_unconfirmed and not res.mergeable


def test_rollback_flag_blocks_mergeable_by_itself():
    good = dict(ok=True, pr_number=1, head_sha="abc", tests_passed=True, checklist=True)
    assert Result(**good).mergeable
    assert not Result(**good, rollback_unconfirmed=True).mergeable


# --- P1-03: неизвестное число тестов -----------------------------------------

def test_unknown_test_count_is_not_a_confirmed_pass():
    assert Result(ok=True, tests_passed=True, tests_ran=None).tests_count_unknown
    assert not Result(ok=True, tests_passed=True, tests_ran=3).tests_count_unknown
    assert not Result(ok=True, tests_passed=False, tests_ran=None).tests_count_unknown
    assert not Result(ok=True, tests_passed=True, tests_ran=None,
                      site_check=True).tests_count_unknown, "у сайта счёта нет по природе"


def test_unknown_test_count_stops_auto_merge_but_a_known_one_passes(tmp_path):
    bot = _auto_bot(tmp_path, "lymarartem/site")
    task = Task(5, "t", repo="lymarartem/site")
    base = dict(ok=True, pr_number=7, tests_passed=True, head_sha="abc1234", checklist=True)
    assert asyncio.run(bot.try_auto_merge(task, Result(**base), "lymarartem/site")) is None
    assert bot.gh.merged == []
    assert asyncio.run(bot.try_auto_merge(task, Result(**base, tests_ran=5),
                                          "lymarartem/site")) == "m3rg3d"


def test_zero_unknown_and_known_counts_give_different_outcomes(tmp_path, monkeypatch):
    remote = _make_remote(tmp_path, {"app.py": "x = 1\n"})
    cfg = Settings(github_token="tok", github_repo="o/r", workspace=tmp_path / "ws",
                   agent_cmd=f'"{sys.executable}" "{_agent(tmp_path, "pathlib.Path(chr(110)+chr(46)+chr(116)).write_text(chr(120))")}"')

    async def unknown(self, repo=""):
        return True, "всё хорошо", None

    monkeypatch.setattr(Worker, "run_tests", unknown)
    res = asyncio.run(Worker(cfg, FakeGitHub(remote)).handle(Task(70, "t")))
    assert res.ok and res.tests_count_unknown
    assert any("не распознано" in w for w in res.warnings), res.warnings


# --- P1-04: цена привязана к своему товару -----------------------------------

BRIEF = """Магазин
Товары:
Каска М35 | 4500 | kaska.jpg | стальная
Фляга | 1200 | flyaga.jpg | алюминий
"""


def _shop(tmp_path, products, brief=BRIEF):
    (tmp_path / "BRIEF.md").write_text(brief, encoding="utf-8")
    import json
    (tmp_path / "products.json").write_text(json.dumps({"products": products}), encoding="utf-8")
    return webcheck.check_shop(tmp_path)


def _p(name, price, i):
    return {"id": f"p{i}", "name": name, "price": price}


def test_matching_prices_pass(tmp_path):
    assert _shop(tmp_path, [_p("Каска М35", 4500, 1), _p("Фляга", 1200, 2)]) == []


def test_swapped_prices_between_two_products_are_caught(tmp_path):
    problems = _shop(tmp_path, [_p("Каска М35", 1200, 1), _p("Фляга", 4500, 2)])
    assert len(problems) == 2 and all("не совпадает" in p for p in problems)


def test_a_price_taken_from_another_field_does_not_count(tmp_path):
    brief = "Фляга | 1200 | flyaga.jpg | 1945 год\n"
    assert any("не совпадает" in p for p in _shop(tmp_path, [_p("Фляга", 1945, 1)], brief))


def test_a_product_missing_from_the_brief_rows_is_reported(tmp_path):
    problems = _shop(tmp_path, [_p("Каска М35", 4500, 1), _p("Штык", 4500, 2)])
    assert len(problems) == 1 and "Штык" in problems[0] and "нет в строках" in problems[0]


def test_names_match_without_case_and_extra_spaces(tmp_path):
    assert _shop(tmp_path, [_p("  каска   м35 ", 4500, 1)]) == []


def test_template_header_line_is_not_a_product_row():
    rows = webcheck.brief_rows("название | цена числом | файл фото | описание\n"
                               "- Каска | 4 500 | k.jpg | ок\n")
    assert rows == [("Каска", "4 500")]


def test_free_text_brief_keeps_the_old_global_check(tmp_path):
    brief = "Продаём каску за 4500 и флягу за 1200."
    assert _shop(tmp_path, [_p("Каска", 4500, 1)], brief) == []
    assert any("нет в BRIEF" in p for p in _shop(tmp_path, [_p("Каска", 999, 1)], brief))
