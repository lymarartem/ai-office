"""Планировщик: разбор просьбы на задачи.

Главное свойство, которое здесь сторожится, — план ничего не создаёт и не
меняет сам. Система, которая пока не умеет судить свою работу, не должна
выбирать себе работу: ошибка плана иначе расходится сразу по нескольким
задачам, и каждая отчитается, что всё хорошо.
"""
import asyncio
import dataclasses
import sys

import pytest

from office import planner
from office.config import Settings
from office.worker import Task, plan_args
from test_office import ONE, FakeQuery, FakeUpdate, PlanGH, RecoverGH, _bot, _plan


ANSWER = """ЗАДАЧА: Сверстать первый экран
Логотип, заголовок, кнопка заказа.
Проверка: страница открывается, кнопка ведёт к форме.

ЗАДАЧА: Форма заказа
Имя, телефон, комментарий. Отправка на почту.
"""


def test_reads_the_tasks_and_their_bodies():
    found, why = planner.parse(ANSWER)
    assert why == ""
    assert [p.title for p in found] == ["Сверстать первый экран", "Форма заказа"]
    assert "кнопка ведёт к форме" in found[0].body
    assert "Отправка на почту" in found[1].body


def test_the_body_of_the_last_task_is_not_lost():
    """Хвост после последнего заголовка — тело, а не мусор. На этом мы уже
    обжигались в разборе /task: там отрезанный хвост свалили на агента."""
    found, _ = planner.parse(ANSWER)
    assert found[-1].body.strip().endswith("Отправка на почту.")


@pytest.mark.parametrize("answer, hint", [
    ("", "не ответил"),
    ("   ", "не ответил"),
    ("Я подумал и решил, что надо сделать лендинг.", "ЗАДАЧА"),
])
def test_a_bad_answer_is_explained_not_swallowed(answer, hint):
    found, why = planner.parse(answer)
    assert found == []
    assert hint in why


def test_duplicate_titles_collapse():
    """Повтор — почти всегда агент продублировал пункт. Две одинаковые задачи
    хуже потерянной: цикл возьмёт обе и сделает работу дважды."""
    found, _ = planner.parse("ЗАДАЧА: Форма\nа\n\nЗАДАЧА: форма\nб\n")
    assert len(found) == 1


def test_a_runaway_plan_is_refused_with_the_count():
    """Число задач жёсткое, а не «MAX_TASKS + 3».

    Первая версия этого теста брала предел из самого модуля и потому проходила
    при любом его значении — мутация подняла предел до десяти тысяч, и тест
    остался зелёным. Проверять ограничение его же константой бессмысленно.
    """
    answer = "".join(f"ЗАДАЧА: пункт {n}\nтело\n\n" for n in range(30))
    found, why = planner.parse(answer)
    assert found == []
    assert "30" in why


def test_a_dozen_tasks_still_pass():
    """Граница должна отсекать разбег, а не нормальный большой план."""
    answer = "".join(f"ЗАДАЧА: пункт {n}\nтело\n\n" for n in range(10))
    found, why = planner.parse(answer)
    assert why == "" and len(found) == 10


def test_long_titles_are_trimmed_but_the_body_survives():
    long = "д" * 400
    found, _ = planner.parse(f"ЗАДАЧА: {long}\nтело задачи\n")
    assert len(found[0].title) == planner.TITLE_LIMIT
    assert found[0].body == "тело задачи"


def test_the_planning_agent_cannot_write_anything():
    """Запрет на запись не на словах: инструментов записи агенту не выдано."""
    args = plan_args(Settings(agent_cmd="claude", sandbox="none"))
    tools = args[args.index("--allowedTools") + 1]
    for forbidden in ("Edit", "Write", "Bash"):
        assert forbidden not in tools
    assert "Read" in tools


def test_the_planning_agent_runs_in_plan_mode():
    args = plan_args(Settings(agent_cmd="claude", sandbox="none"))
    assert args[args.index("--permission-mode") + 1] == "plan"


def test_planning_is_capped_tighter_than_working():
    """План — это чтение и список. Не уложился — значит бродит, а не планирует."""
    cfg = Settings(agent_cmd="claude", sandbox="none", agent_max_turns=200)
    args = plan_args(cfg)
    assert int(args[args.index("--max-turns") + 1]) <= 20


def test_the_message_lists_titles_and_asks_before_doing_anything():
    found, _ = planner.parse(ANSWER)
    text = planner.as_message("лендинг для кофейни", found)
    assert "1. Сверстать первый экран" in text
    assert "2. Форма заказа" in text
    assert "Создать" in text, "список без вопроса читается как «уже сделано»"


# --- планировщик и цикл задач делят одного агента -----------------------


class SlowAgent:
    """Worker, у которого запуск агента идёт заметное время."""
    def __init__(self, tmp_path, delay=0.3):
        from office.worker import Worker
        self.worker = Worker(Settings(workspace=tmp_path / "ws"), object())
        self.delay = delay
        self.running = 0
        self.at_once = 0

        async def fake_run(*args, **kw):
            self.running += 1
            self.at_once = max(self.at_once, self.running)
            try:
                await asyncio.sleep(self.delay)
                return 0, '{"result": "ЗАДАЧА: пункт\\nтело"}'
            finally:
                self.running -= 1
                self.worker._proc, self.worker._tree = None, None

        self.worker._run = fake_run


def test_the_planner_and_a_task_never_run_the_agent_at_once(tmp_path):
    """Один агент на машине. Параллельно они и репозиторий читают-пишут разом,
    и ручка процесса в Worker одна — второй запуск затирает первую."""
    slow = SlowAgent(tmp_path)

    async def both():
        await asyncio.gather(slow.worker.plan("лендинг", "o/r"),
                             slow.worker.plan("форма", "o/r"))

    asyncio.run(both())
    assert slow.at_once == 1, f"агент запускался {slow.at_once} раза разом"


def test_a_task_and_a_plan_serialise_against_each_other(tmp_path):
    """Настоящий сценарий: цикл берёт задачу, пока план ещё думает.

    Без замка второй запуск затирал `self._proc`, и /cancel переставал убивать
    кого-либо: аварийный тормоз возвращал False, а агент дожигал токены.
    """
    slow = SlowAgent(tmp_path)
    worker = slow.worker
    worker.prepare_repo = _noop
    worker.run_tests = _no_tests

    async def both():
        await asyncio.gather(worker.plan("лендинг", "o/r"),
                             worker.handle(Task(1, "задача", "", repo="o/r")))

    asyncio.run(both())
    assert slow.at_once == 1, f"агент запускался {slow.at_once} раза разом"


async def _noop(*a, **kw):
    return None


async def _no_tests(*a, **kw):
    return None, ""


# --- проводка кнопок ----------------------------------------------------


def test_every_button_we_draw_reaches_a_handler(tmp_path):
    """Фильтр обработчика должен покрывать все callback_data, что мы рисуем.

    Кнопки плана не работали именно так: фильтр был на `merge|close`, библиотека
    молча выбрасывала нажатие, и не появлялось ни ошибки, ни строчки в журнале.
    Прежние тесты этого не видели, потому что звали обработчик напрямую, минуя
    регистрацию: проверяли обработчик, а не проводку.
    """
    import re

    from office import bot as botmod

    drawn = {"merge:1", "close:1", "plan:1", "noplan:1"}
    pattern = re.compile(botmod.BUTTONS)
    missed = sorted(d for d in drawn if not pattern.match(d))
    assert not missed, f"эти кнопки не дойдут ни до одного обработчика: {missed}"


def test_the_plan_buttons_carry_data_the_filter_accepts(tmp_path):
    """Сверяем не выдуманные строки, а то, что реально уезжает в Telegram."""
    import re

    from office import bot as botmod

    bot = _bot(tmp_path)
    bot.gh = PlanGH()
    msg = _plan(bot, "лендинг", ONE)
    pattern = re.compile(botmod.BUTTONS)
    for row in msg.markups[-1].inline_keyboard:
        for button in row:
            assert pattern.match(button.callback_data), \
                f"кнопка «{button.text}» несёт {button.callback_data}, фильтр её не примет"


def test_a_plan_that_created_nothing_survives_for_a_retry(tmp_path):
    """Полный провал почти всегда чинится снаружи — правами токена.

    Так и вышло на первом живом прогоне: обе задачи упали на 403, план удалился,
    и работу агента пришлось оплачивать заново. Создало ноль — значит дублировать
    нечего, и кнопка должна остаться живой.
    """
    bot = _bot(tmp_path)
    bot.gh = PlanGH(fail_on="__all__")
    bot.gh.create_issue = _always_403
    msg = _plan(bot, "лендинг", ONE)
    plan_id = int(msg.markups[-1].inline_keyboard[0][0].callback_data.split(":")[1])

    q = FakeQuery(f"plan:{plan_id}")
    asyncio.run(bot.on_button(FakeUpdate(q), None))

    assert bot.store.plan(plan_id) is not None, "план потерян, платить за него снова"
    assert "План сохранён" in q.message.replies[-1]


def test_a_plan_that_created_something_is_forgotten(tmp_path):
    """Иначе второе нажатие создало бы часть задач по второму разу."""
    bot = _bot(tmp_path)
    bot.gh = PlanGH()
    msg = _plan(bot, "лендинг", ONE)
    plan_id = int(msg.markups[-1].inline_keyboard[0][0].callback_data.split(":")[1])

    asyncio.run(bot.on_button(FakeUpdate(FakeQuery(f"plan:{plan_id}")), None))
    assert bot.store.plan(plan_id) is None


def _always_403(title, body="", repo=None):
    from office.github import GitHubError
    raise GitHubError("нет доступа", 403)


# --- созданное планом должно попасть в очередь --------------------------


def test_created_tasks_go_into_the_queue_not_only_into_github(tmp_path):
    """GitHub опрашивается только при старте бота.

    Поэтому задачу мало завести — её надо положить в очередь, как это делает
    /task. Без этого план создавал issue, а /status честно отвечал «в очереди: 0»,
    и до перезапуска цикл их не видел.
    """
    bot = _bot(tmp_path)
    bot.gh = PlanGH()
    msg = _plan(bot, "лендинг", ONE)
    plan_id = int(msg.markups[-1].inline_keyboard[0][0].callback_data.split(":")[1])

    asyncio.run(bot.on_button(FakeUpdate(FakeQuery(f"plan:{plan_id}")), None))
    assert bot.store.pending() == len(ONE), "задачи есть в GitHub, но не в очереди"


def test_recover_reads_issues_from_the_active_project(tmp_path):
    """Раньше issues читались из репозитория в .env, а помечались активным.

    Задача из одного репозитория поехала бы делаться в другом — тот же класс,
    что мы уже ловили на кнопках PR.
    """
    bot = _bot(tmp_path)
    bot.store.add_project("o/other", "main")
    bot.store.set_active("o/other")
    gh = RecoverGH()
    bot.gh = gh
    asyncio.run(bot.recover())
    assert gh.asked == ["o/other"], f"спросили не тот репозиторий: {gh.asked}"


def test_recover_keeps_the_project_branch_not_the_one_from_env(tmp_path):
    """Пустая ветка откатывается к .env — к ветке совсем другого проекта.

    Вживую это выглядело так: `git fetch origin rebuild → couldn't find remote
    ref rebuild`, падение за две секунды, до всякого агента. /task этим не
    страдал, потому что ветку передаёт.
    """
    bot = _bot(tmp_path)
    bot.cfg = dataclasses.replace(bot.cfg, base_branch="rebuild")
    bot.worker.cfg = bot.cfg
    bot.store.add_project("o/other", "main")
    bot.store.set_active("o/other")
    bot.gh = RecoverGH()
    asyncio.run(bot.recover())
    claimed = bot.store.claim()
    assert claimed.base == "main", \
        f"задача уедет на ветку {claimed.base!r}, которой нет в проекте"


# --- обещание вернуться к задаче должно быть правдой --------------------


def test_a_failed_task_goes_back_into_the_queue(tmp_path, monkeypatch):
    """Бот писал «вернусь к ней позже» и не возвращался.

    claim() берёт только queued, recover() знакомые задачи пропускает, а провал
    оседал в failed. Тупик, про который владельцу говорили обратное. Замысел
    виден по previous_error: код повтора был написан, попасть в него было нельзя.
    """
    from office.store import Store
    monkeypatch.setattr(Store, "RETRY_AFTER", 0)  # пауза проверяется отдельно
    bot = _bot(tmp_path)
    bot.store.add(1, "задача", "", "o/r", "main")
    bot.store.claim()
    bot.store.fail("o/r", 1, "git fetch упал")

    again = bot.store.claim()
    assert again is not None, "задача не вернулась в очередь — обещание было ложью"
    assert again.issue == 1 and again.attempts == 1


def test_the_reason_survives_the_requeue(tmp_path):
    """Иначе агент на второй попытке повторит свою же ошибку."""
    bot = _bot(tmp_path)
    bot.store.add(1, "задача", "", "o/r", "main")
    bot.store.claim()
    bot.store.fail("o/r", 1, "couldn't find remote ref rebuild")
    assert "remote ref rebuild" in bot.store.last_failure("o/r", 1)


def test_the_last_attempt_really_is_the_last(tmp_path):
    """Исчерпав лимит, задача обязана выбыть, иначе цикл будет жечь токены вечно."""
    bot = _bot(tmp_path)
    bot.store.add(1, "задача", "", "o/r", "main")
    for _ in range(bot.store.limit):
        bot.store.claim()
        bot.store.fail("o/r", 1, "опять")
    assert bot.store.claim() is None
    assert bot.store.exhausted("o/r", 1)


def test_an_empty_repo_does_not_get_python_imposed_on_it(tmp_path):
    """Пустой репозиторий — самый частый случай у клиента, и самый опасный.

    Вживую: задача «библиотека на JavaScript», репозиторий с одним README,
    а правила велели «добавь тесты НОВЫМ файлом tests/test_*.py». Агент написал
    pytest и был прав — он выполнял инструкцию.
    """
    from office.worker import build_prompt
    from office.verify import detect
    (tmp_path / "README.md").write_text("пусто", encoding="utf-8")
    p = build_prompt(Task(1, "Библиотека разбора CSV на JavaScript"),
                     check=detect(tmp_path))
    assert "tests/test_*.py" not in p
    assert "conftest.py" not in p and "pytest" not in p


def test_the_agent_is_told_to_create_a_gitignore(tmp_path):
    """Свежий репозиторий приходит без .gitignore, и мусор валит задачу.

    Вживую: агент прогнал тесты, после них остался __pycache__, сторож поймал
    его и не дал запушить. Защита сработала правильно, но попытка сгорела на
    том, о чём агента никто не предупредил.
    """
    from office.worker import build_prompt
    p = build_prompt(Task(1, "Библиотека"))
    assert ".gitignore" in p
    assert "не коммить" in p


def test_the_site_prompt_stays_free_of_that(tmp_path):
    """У лендинга нет ни зависимостей, ни кешей — лишнее правило только путает."""
    from office.worker import build_prompt
    p = build_prompt(Task(1, "Лендинг"), site=True)
    assert ".gitignore" not in p


def test_a_retry_waits_instead_of_burning_the_attempts(tmp_path):
    """Детерминированная ошибка не должна съедать все попытки за секунды.

    Вживую: `git clean` упирался в папку, которую держал OneDrive, задача падала,
    тут же возвращалась в очередь и тут же бралась снова. Три провала за три
    секунды, три одинаковых сообщения владельцу и исчерпанный лимит.
    """
    from office.store import Store
    st = Store(tmp_path / "office.db")
    st.add(1, "задача", "", "o/r", "main")
    st.claim()
    st.fail("o/r", 1, "git clean упёрся в OneDrive")

    assert st.claim() is None, "задача взята сразу — попытки сгорят за секунды"


def test_the_wait_ends(tmp_path, monkeypatch):
    """Пауза не должна превращаться в вечное забвение."""
    from office.store import Store
    st = Store(tmp_path / "office.db")
    st.add(1, "задача", "", "o/r", "main")
    st.claim()
    st.fail("o/r", 1, "упало")

    monkeypatch.setattr(Store, "RETRY_AFTER", 0)
    again = st.claim()
    assert again is not None and again.attempts == 1


def test_a_fresh_task_is_not_made_to_wait(tmp_path):
    """Пауза — про повтор. Новую задачу заставлять ждать незачем."""
    from office.store import Store
    st = Store(tmp_path / "office.db")
    st.add(1, "задача", "", "o/r", "main")
    assert st.claim() is not None


def test_a_stubborn_file_does_not_kill_the_task(tmp_path):
    """Уборка рабочей копии — гигиена, а не правильность.

    Вживую: OneDrive держал открытой одну папку, `git clean` вернул 1 с
    предупреждением, и подготовка падала. Репозиторий становился неработоспособен
    навсегда: каждая следующая задача умирала на том же месте, не дойдя до
    агента. То, что действительно важно, ловит сторож мусора перед push.
    """
    from office.worker import Worker
    worker = Worker(Settings(workspace=tmp_path / "ws"), object())
    worker.repo_dir.mkdir(parents=True, exist_ok=True)
    (worker.repo_dir / ".git").mkdir(exist_ok=True)
    seen = []

    async def fake_run(*args, **kw):
        # Заглушка обязана вести себя как настоящий _run: при check=True ненулевой
        # код возврата бросает исключение. Без этого тест проверял бы заглушку, а
        # не код — мутация с возвратом check=True спокойно его переживала.
        seen.append(args)
        code = 1 if args[:3] == ("git", "clean", "-fdx") else 0
        out = "warning: failed to remove tests/__pycache__: Permission denied" if code else ""
        if code and kw.get("check", True):
            raise RuntimeError(f"{' '.join(args[:3])} → код {code}\n{out}")
        return code, out

    worker._run = fake_run
    asyncio.run(worker.prepare_repo(Task(1, "задача", "", repo="o/r", base_branch="main")))
    assert any(a[:3] == ("git", "clean", "-fdx") for a in seen), "уборку вообще не звали"
    assert seen[-1][:3] == ("git", "checkout", "--force"), "ветку задачи так и не создали"


@pytest.mark.parametrize("path", [
    "test/csv.test.js", "test/csv.spec.ts", "tests/parser_test.go",
    "tests/ParserTest.php", "tests/test_csv.py", "tests/csv_test.py",
])
def test_the_gate_recognises_tests_of_every_stack(path):
    """Шлюз не узнавал тесты чужих стеков и блокировал merge за них.

    Вживую: агент по правилам Node положил `test/csv.test.js`, а шлюз увидел
    «не-тест внутри test/». Мы сами велели ему следовать правилам его стека.
    """
    from office.worker import gate_violations
    assert gate_violations([("A", path)]) == [], f"{path} принят за чужеродный файл"


def test_the_gate_still_guards_against_junk_in_the_test_folder():
    """Защита должна остаться: подсунуть в tests/ что угодно по-прежнему нельзя."""
    from office.worker import gate_violations
    assert gate_violations([("A", "tests/secrets.json")])
