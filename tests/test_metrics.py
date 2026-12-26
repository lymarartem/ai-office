"""Метрики по журналу: считаем только записанное, остальное называем неизвестным."""
import sqlite3

from office import metrics
from office.store import Store
from tests.test_office import (ButtonGH, LoopApp, OneTaskWorker, _bot, _press_btn,
                               _run_loop_once)
from office.worker import Result

REPO = "o/site"


def ev(kind, detail="", usd=0.0, i=[0]):
    i[0] += 1
    return {"id": i[0], "kind": kind, "detail": detail, "usd": usd}


def task(status, *events):
    return {"repo": REPO, "issue": 1, "status": status, "events": list(events)}


def claimed(n=1):
    return [ev("claimed", f"попытка {k}") for k in range(1, n + 1)]


MERGED_CLEAN = task("done", ev("queued"), *claimed(1), ev("cost", "claim:1", 0.4),
                    ev("pr-open"), ev("merged"))


# --- разбор одной задачи ---

def test_done_without_a_merge_is_not_a_success():
    t = task("done", ev("queued"), *claimed(1), ev("pr-open"))
    assert metrics.classify(t)["outcome"] == "waiting"


def test_done_older_than_the_outcome_log_is_unknown_not_a_win_or_a_loss():
    t = task("done", ev("queued"), *claimed(1))
    assert metrics.classify(t)["outcome"] == "unknown"


def test_clean_merge_is_first_pass():
    c = metrics.classify(MERGED_CLEAN)
    assert c["outcome"] == "merged" and c["first_pass"] and not c["intervention"]


def test_auto_merge_counts_as_merged():
    t = task("done", ev("queued"), *claimed(1), ev("auto-merged"))
    assert metrics.classify(t)["outcome"] == "merged"


def test_second_attempt_is_not_first_pass():
    t = task("done", ev("queued"), *claimed(2), ev("failed"), ev("merged"))
    c = metrics.classify(t)
    assert c["outcome"] == "merged" and c["attempts"] == 2 and not c["first_pass"]


def test_owner_retry_is_an_intervention_even_if_the_task_then_merges():
    t = task("done", ev("queued"), *claimed(1), ev("exhausted"),
             ev("queued", "возврат в очередь по просьбе владельца"), *claimed(1), ev("merged"))
    c = metrics.classify(t)
    assert c["intervention"] and not c["first_pass"]


def test_blocked_pr_is_an_intervention():
    t = task("done", ev("queued"), *claimed(1), ev("pr-open"), ev("pr-blocked", "гейт"))
    assert metrics.classify(t)["intervention"]


def test_closed_pr_is_rejected_and_an_intervention():
    t = task("done", ev("queued"), *claimed(1), ev("pr-open"), ev("pr-closed"))
    c = metrics.classify(t)
    assert c["outcome"] == "rejected" and c["intervention"]


def test_exhausted_task_is_rejected_without_owner_intervention():
    t = task("exhausted", ev("queued"), *claimed(3), ev("exhausted"))
    c = metrics.classify(t)
    assert c["outcome"] == "rejected" and not c["intervention"]


def test_a_busy_executor_claim_is_not_an_attempt():
    t = task("done", ev("queued"), *claimed(2),
             ev("failed", "исполнитель был занят"), ev("merged"))
    c = metrics.classify(t)
    assert c["attempts"] == 1 and c["first_pass"]


def test_cancelled_and_running_are_kept_out_of_the_rate():
    assert metrics.classify(task("cancelled", ev("queued")))["outcome"] == "cancelled"
    assert metrics.classify(task("running", ev("queued")))["outcome"] == "active"
    assert metrics.classify(task("queued", ev("queued")))["outcome"] == "active"


# --- расчёт по выборке ---

def _sample():
    return [
        MERGED_CLEAN,
        task("done", ev("queued"), *claimed(2), ev("cost", "claim:a", 0.3),
             ev("cost", "claim:b", 0.3), ev("merged")),            # влито со 2-й попытки
        task("exhausted", ev("queued"), *claimed(3), ev("cost", "claim:c", 0.9)),
        task("done", ev("queued"), *claimed(1), ev("pr-open")),     # ждёт
        task("done", ev("queued"), *claimed(1)),                    # старая, исход неизвестен
        task("running", ev("queued")),
    ]


def test_compute_counts_each_metric_on_the_right_denominator():
    m = metrics.compute(_sample())
    assert m["outcomes"] == {"merged": 2, "rejected": 1, "waiting": 1, "active": 1,
                             "cancelled": 0, "unknown": 1}
    assert (m["completion"]["count"], m["completion"]["n"]) == (2, 3)
    assert (m["first_pass"]["count"], m["first_pass"]["n"]) == (1, 3)
    # наблюдаемые: 2 влито + 1 отклонена + 1 ждёт = 4; вмешательств нет
    assert (m["intervention"]["count"], m["intervention"]["n"]) == (0, 4)


def test_unknown_outcomes_do_not_dress_up_the_rate():
    only_old = [task("done", ev("queued"), *claimed(1)) for _ in range(10)]
    m = metrics.compute(only_old)
    assert m["completion"]["n"] == 0 and m["completion"]["value"] is None
    text = metrics.report(m)
    assert "исход неизвестен 10" in text and "Task Completion: нет данных" in text


def test_cost_per_task_and_per_merged_use_only_known_prices():
    m = metrics.compute(_sample())
    c = m["cost"]
    # цена известна у трёх из четырёх наблюдаемых (ждущая без цены)
    assert c["n"] == 3 and c["unknown"] == 1
    assert abs(c["per_task"] - (0.4 + 0.6 + 0.9) / 3) < 1e-9
    # все траты завершённых (1.9) делим на влитые (2), а не на задачи
    assert abs(c["per_merged"] - 0.95) < 1e-9 and c["merged_n"] == 2


def test_small_sample_is_flagged():
    text = metrics.report(metrics.compute(_sample()))
    assert "(2 из 3)" in text and "мало данных" in text


def test_enough_data_drops_the_warning():
    many = [MERGED_CLEAN] * metrics.MIN_TASKS
    text = metrics.report(metrics.compute(many))
    assert "Task Completion: 100% (5 из 5)" in text
    assert "мало данных" not in text.split("Cost per Task")[0]


def test_empty_window_says_so():
    assert "считать нечего" in metrics.report(metrics.compute([]))


def test_every_line_shows_its_sample_size():
    text = metrics.report(metrics.compute(_sample()))
    assert "(2 из 3)" in text and "(1 из 3)" in text and "(0 из 4)" in text and "n=3" in text


# --- журнал в базе ---

def test_outcome_is_recorded_once(tmp_path):
    s = Store(tmp_path / "o.db")
    s.add(1, "t", "", REPO)
    assert s.record_outcome(REPO, 1, "merged", "кнопкой") is True
    assert s.record_outcome(REPO, 1, "merged", "кнопкой") is False
    kinds = [e["kind"] for e in s.task_facts()[0]["events"]]
    assert kinds.count("merged") == 1


def test_cost_is_recorded_once_per_attempt(tmp_path):
    s = Store(tmp_path / "o.db")
    s.add(1, "t", "", REPO)
    s.claim()
    assert s.record_cost(REPO, 1, 0.25) is True
    assert s.record_cost(REPO, 1, 0.25) is False, "повторная запись той же попытки задвоила цену"
    s.fail(REPO, 1, "упала")
    s.db.execute("UPDATE tasks SET updated_at=0")      # пауза перед повтором прошла
    s.claim()
    assert s.record_cost(REPO, 1, 0.5) is True
    assert metrics.classify(s.task_facts()[0])["cost"] == 0.75


def test_zero_or_unknown_cost_is_not_written_as_free(tmp_path):
    s = Store(tmp_path / "o.db")
    s.add(1, "t", "", REPO)
    s.claim()
    assert s.record_cost(REPO, 1, 0) is False
    assert metrics.classify(s.task_facts()[0])["cost"] is None


def test_history_survives_a_restart(tmp_path):
    path = tmp_path / "o.db"
    s = Store(path)
    s.add(1, "t", "", REPO)
    s.claim()
    s.record_cost(REPO, 1, 0.4)
    s.finish(REPO, 1)
    s.record_outcome(REPO, 1, "pr-open")
    s.record_outcome(REPO, 1, "merged")
    s.close()
    again = Store(path)
    m = metrics.compute(again.task_facts())
    assert m["outcomes"]["merged"] == 1 and m["cost"]["per_task"] == 0.4


def test_old_database_without_the_cost_column_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL "
               "DEFAULT '', issue INTEGER NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, "
               "detail TEXT NOT NULL DEFAULT '')")
    db.execute("INSERT INTO events (repo, issue, at, kind) VALUES ('o/r', 1, 0, 'queued')")
    db.commit()
    db.close()
    s = Store(path)
    assert {r["name"] for r in s.db.execute("PRAGMA table_info(events)")} >= {"usd"}
    assert s.db.execute("SELECT usd FROM events").fetchone()["usd"] == 0


def test_requeued_task_starts_a_fresh_life(tmp_path):
    """Прошлый Merge той же задачи не должен засчитываться новому прогону."""
    s = Store(tmp_path / "o.db")
    s.add(1, "t", "", REPO)
    s.claim()
    s.finish(REPO, 1)
    s.record_outcome(REPO, 1, "pr-open")
    s.record_outcome(REPO, 1, "merged")
    assert s.add(1, "t2", "", REPO) is True        # заново поставлена
    ev_kinds = [e["kind"] for e in s.task_facts()[0]["events"]]
    assert "merged" not in ev_kinds and "claimed" not in ev_kinds
    assert s.record_outcome(REPO, 1, "merged") is True


# --- проводка в боте ---

def test_loop_records_cost_and_pr_open_for_a_ready_pr(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    bot.worker = OneTaskWorker(Result(ok=True, pr_number=5, pr_url="u", tests_passed=True,
                                      head_sha="abc1234", checklist=True, cost_usd=0.42))
    bot.store.add(4, "Цены", "", REPO, "main")
    _run_loop_once(bot, LoopApp())
    c = metrics.classify(bot.store.task_facts()[0])
    assert c["outcome"] == "waiting" and c["cost"] == 0.42 and not c["intervention"]


def test_loop_marks_a_blocked_pr_with_its_reason(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    bot.worker = OneTaskWorker(Result(ok=True, pr_number=5, pr_url="u", tests_passed=True,
                                      head_sha="abc1234", checklist=True,
                                      unmet=["пункт"], cost_usd=0.1))
    bot.store.add(4, "Цены", "", REPO, "main")
    _run_loop_once(bot, LoopApp())
    events = bot.store.task_facts()[0]["events"]
    blocked = [e for e in events if e["kind"] == "pr-blocked"]
    assert len(blocked) == 1 and "незакрытые пункты" in blocked[0]["detail"]
    assert metrics.classify(bot.store.task_facts()[0])["intervention"]


def test_failed_task_is_not_logged_as_an_open_pr(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    bot.worker = OneTaskWorker(Result(ok=False, error="не вышло", pr_number=5,
                                      tests_passed=False, head_sha="abc"))
    bot.store.add(4, "Цены", "", REPO, "main")
    _run_loop_once(bot, LoopApp())
    kinds = [e["kind"] for e in bot.store.task_facts()[0]["events"]]
    assert "pr-open" not in kinds and "pr-blocked" not in kinds


def test_auto_merge_makes_a_merged_first_pass_task(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    bot.store.add_project(REPO, "main")
    bot.store.set_active(REPO)
    bot.store.set_autonomous(REPO, True)
    bot.worker = OneTaskWorker(Result(ok=True, pr_number=5, pr_url="u", tests_passed=True,
                                      head_sha="abc1234", checklist=True, cost_usd=0.3,
                                      tests_ran=12))
    bot.store.add(4, "Цены", "", REPO, "main")
    _run_loop_once(bot, LoopApp())
    c = metrics.classify(bot.store.task_facts()[0])
    assert c["outcome"] == "merged" and c["first_pass"] and c["cost"] == 0.3


def test_merge_and_close_buttons_write_the_outcome_once(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    bot.store.add(7, "a", "", REPO)
    aid = bot.store.approve(REPO, 8, "deadbee", issue=7)
    _press_btn(bot, f"merge:{aid}")
    _press_btn(bot, f"merge:{aid}")                    # повторное нажатие
    kinds = [e["kind"] for e in bot.store.task_facts()[0]["events"]]
    assert kinds.count("merged") == 1

    bot.store.add(9, "b", "", REPO)
    aid = bot.store.remember_pr(REPO, 10, issue=9)
    _press_btn(bot, f"close:{aid}")
    facts = {f["issue"]: f for f in bot.store.task_facts()}
    assert metrics.classify(facts[9])["outcome"] == "rejected"


def test_button_for_a_pr_without_a_task_does_not_invent_an_outcome(tmp_path):
    bot = _bot(tmp_path)
    bot.gh = ButtonGH()
    aid = bot.store.approve(REPO, 8, "deadbee")        # issue неизвестен
    _press_btn(bot, f"merge:{aid}")
    assert bot.store.task_facts() == []


def test_stats_command_shows_samples_and_the_unknowns(tmp_path):
    from tests.test_office import _text_update
    bot = _bot(tmp_path)
    bot.store.add(1, "t", "", REPO)
    bot.store.claim()
    bot.store.finish(REPO, 1)                          # done без записи исхода
    upd = _text_update('/stats')
    asyncio.run(bot.cmd_stats(upd, type("C", (), {"args": []})()))
    text = upd.message.replies[-1]
    assert "исход неизвестен 1" in text and "нет данных" in text and "Техническое" in text


import asyncio  # noqa: E402


def test_zero_price_event_is_not_a_known_price():
    t = task("done", ev("queued"), *claimed(1), ev("cost", "claim:z", 0.0), ev("merged"))
    assert metrics.classify(t)["cost"] is None


def test_owner_retry_keeps_the_history_of_the_same_task(tmp_path):
    """/retry — та же задача: прошлые попытки остаются, иначе самые мучившиеся
    задачи выглядели бы с чистого листа и с одной попыткой."""
    s = Store(tmp_path / "o.db")
    s.add(1, "t", "", REPO)
    for _ in range(3):
        s.db.execute("UPDATE tasks SET updated_at=0")
        s.claim()
        s.fail(REPO, 1, "упала")
    assert s.retry(REPO, 1) == "exhausted"
    s.claim()
    s.finish(REPO, 1)
    s.record_outcome(REPO, 1, "pr-open")
    s.record_outcome(REPO, 1, "merged")
    c = metrics.classify(s.task_facts()[0])
    assert c["attempts"] == 4 and c["intervention"] and not c["first_pass"]
