"""Telegram-пульт AI Office 2.0. Отвечает только владельцу."""
import asyncio
import functools
from pathlib import Path
import json
import logging
import os
import re
import time

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup,
                      InputMediaPhoto, Update)
from telegram.error import BadRequest, NetworkError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from office.config import Settings, cloud_folder
from office import heartbeat, ram
from office.github import GitHub, GitHubError
from office import metrics, offthread, planner, testcount
from office.secrets import redact
from office.store import (BUSY_DETAIL, MERGED, PR_BLOCKED, PR_CLOSED, PR_OPEN,
                          QUEUED, RUNNING, Store)
from office import ci_gate, journal, pages, reviewer, updater, version
from office.verify import describe, detect
from office.worker import CLEANUP_UNKNOWN_MESSAGE, Result, Task, Worker, repo_slug

logger = logging.getLogger(__name__)


# Сколько брошенных шагов цикл ещё терпит. Один — случайность: поток доработает
# и отпустит своё. Три подряд значит, что держит их что-то общее, и следующая
# задача встанет там же.
STALLED_MAX = 3
RAM_UNKNOWN_MAX = 3   # незнаний о памяти подряд, после которых говорим владельцу


def explain(err: BaseException | None) -> str:
    """Ошибку владельцу пишем словами, а не трейсбеком."""
    if err is None:
        return "Неизвестная ошибка."
    if isinstance(err, offthread.StepStalled):
        return str(err)
    if isinstance(err, GitHubError):
        # Свой диагноз показываем как есть: обобщать его — значит выбросить
        # готовый ответ и заменить догадкой. Так и было: check_access выяснял,
        # выключены ли Issues или не хватает прав, а владелец получал один и тот
        # же текст про Repository access на оба случая.
        if err.hint:
            return err.hint
        if err.status in (403, 404):
            return ("GitHub не пустил к репозиторию (HTTP {}). Чаще всего токен выдан "
                    "не на этот репозиторий. Проверь Repository access и права "
                    "Contents / Issues / Pull requests.".format(err.status))
        if err.status == 401:
            return "GitHub не принял токен (HTTP 401). Проверь GITHUB_TOKEN в .env."
        if err.status == 422:
            return "GitHub отклонил запрос (HTTP 422): {}".format(redact(str(err))[:300])
        return "GitHub ответил ошибкой: {}".format(redact(str(err))[:300])
    return redact("{}: {}".format(type(err).__name__, err))[:500]

HELP = (
    "AI Office 2.0\n\n"
    "/task <что сделать> — создать задачу для агента\n"
    "   первая строка = заголовок, остальное = описание\n"
    "/plan <просьба> — разложить просьбу на задачи и показать список\n"
    "   ничего не создаётся, пока ты не нажмёшь кнопку\n"
    "/ping — проверить, что бот жив\n"
    "/status — что происходит прямо сейчас\n"
    "/cancel — отменить текущую задачу\n"
    "/queue — что в очереди\n"
    "/projects — список проектов\n"
    "/project owner/repo [ветка] — переключиться или добавить\n"
    "/auto on|off — мёржить зелёные PR без меня (не для самого бота)\n"
    "/verify [команда] — чем проверять проект\n"
    "/form [адрес] — куда сайт проекта шлёт заявки (https)\n"
    "/mode [DEMO|STAGING|PRODUCTION] — режим проекта: что бот не пропустит в Merge\n"
    "/images [ok] — картинки проекта с хешами, ok подтверждает их для PRODUCTION\n"
    "/log [номер] — что происходило\n"
    "/brief [магазин] — бланк задачи на сайт или на магазин: что узнать у заказчика\n"
    "/retry <номер> — вернуть в очередь задачу, которая сдалась\n"
    "/stats [сколько] — как система справляется в последнее время\n"
    "/health — состояние системы и версия сборки\n"
    "/journal — журнал проекта: что бот уже делал (его же видит агент)\n"
    "/help — эта справка"
)


# Бланк задачи на сайт. Агенту велено не выдумывать факты о бизнесе, а ставить
# заглушки — но лучше, чтобы выдумывать было нечего. Бланк перечисляет ровно то,
# что агент иначе заменит на [ЦЕНА], [ЧАСЫ], [АДРЕС]: его заполняют со слов
# заказчика и отправляют боту как есть. Обычный текст без разметки — иначе при
# копировании Telegram унесёт её с собой, и /task придёт текстом, а не командой.
BRIEF = """/task Сайт для [НАЗВАНИЕ]
Чем занимаетесь, одним-двумя предложениями:
Город и адрес:
Телефон:
Почта:
Соцсети:
Часы работы:
Услуги или меню с ценами, по строке на позицию:
Языки сайта:
Какие страницы нужны:
Форма на сайте — запись, бронь или заявка — и куда присылать заявки:
Цвета или сайт, который нравится:"""

SHOP_BRIEF = """/task Магазин для [НАЗВАНИЕ]
Что продаёте, одним-двумя предложениями:
Город и адрес:
Телефон:
Почта:
Соцсети:
Товары, по строке на товар: название | цена числом | файл фото | описание:
Валюта:
Как платят: ссылка на оплату (https) для каждого товара или заявка через форму:
Доставка и куда:
Откуда вещи и чем подтверждается подлинность:
Языки сайта:
Цвета или сайт, который нравится:"""

BRIEF_INTRO = ("Скопируй следующее сообщение, заполни со слов заказчика и отправь мне. "
               "Чего не знаешь — оставь пустым: агент не станет выдумывать, а поставит "
               "заглушку, и проверка страниц покажет список того, что спросить.")

MENU_LINE = re.compile(r"^/(\w+)[^—]*— (.+)$", re.M)
MENU_LIMIT = 256  # столько описания берёт Telegram


def menu_commands() -> list[tuple[str, str]]:
    """Список для меню Telegram, собранный из справки.

    Два списка команд разошлись бы на первой же новой команде, и меню начало бы
    врать — ровно та болезнь, которую мы ищем в самой системе. Поэтому источник
    один: HELP. Строки с отступом — это продолжения описаний, они не команды.
    """
    return [(name, text[:MENU_LIMIT]) for name, text in MENU_LINE.findall(HELP)]


# Имя репозитория становится именем папки, поэтому «..» и прочие сюрпризы отсекаем сразу.
REPO_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def valid_repo(name: str) -> bool:
    parts = name.split("/")
    return (len(parts) == 2 and all(parts)
            and all(REPO_PART.fullmatch(p) and p not in (".", "..") for p in parts))


def folder_size(path) -> int:
    """Клоны проектов копятся и места не освобождают — пусть это видно. В байтах."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def human_size(size: int) -> str:
    """Размер так, чтобы маленькое не выглядело пустым.

    Раньше /health делил на мегабайт нацело, и полмегабайта клонов показывались
    как «0 МБ» — владелец резонно решил, что замер сломан.
    """
    if size < 1024 * 1024:
        return f"{max(1, round(size / 1024)) if size else 0} КБ"
    if size < 1024 ** 3:
        return f"{size / 1024 / 1024:.0f} МБ"
    return f"{size / 1024 ** 3:.1f} ГБ"


def human_time(seconds: int) -> str:
    m, s = divmod(max(seconds, 0), 60)
    return f"{m} мин {s} с" if m else f"{s} с"


TITLE_LIMIT = 120  # заголовок issue держим коротким, иначе его режет сам GitHub


def parse_task_text(text: str) -> tuple[str, str]:
    """'/task Заголовок\\nописание' → ('Заголовок', 'описание').

    Заголовок короткий — но обрезанный заголовок не повод потерять остаток задачи.
    Длинная задача одной строкой целиком уходит в описание, а заголовком становится
    её начало с многоточием. Раньше хвост просто исчезал: агент получал первые 120
    символов ТЗ и даже не знал, что остальное было.
    """
    parts = text.split(maxsplit=1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    if not rest:
        return "", ""
    head, _, body = rest.partition("\n")
    head, body = head.strip(), body.strip()
    if len(head) <= TITLE_LIMIT:
        return head, body
    return head[:TITLE_LIMIT].rstrip() + "…", (head + "\n\n" + body).strip()


def tail_lines(text: str, count: int, width: int = 1200) -> str:
    """Последние строки вывода: без них владелец не видит, почему тесты не прошли."""
    lines = [ln.rstrip() for ln in text.strip().splitlines() if ln.strip()]
    return "\n".join(lines[-count:])[-width:]


def is_connection_blip(update: object, error: BaseException | None) -> bool:
    """Обрыв связи при опросе, а не упавшая команда.

    Признак — нет update (ошибка случилась в get_updates, а не в обработчике)
    и сама ошибка сетевая. Сетевая ошибка внутри команды — не сюда: тогда
    владелец ждёт ответа, и ему надо сказать, что команда не выполнилась.
    """
    # BadRequest в PTB — подкласс NetworkError, но это не обрыв, а ошибка в
    # самом запросе: её глушить нельзя.
    return (update is None and isinstance(error, NetworkError)
            and not isinstance(error, BadRequest))


# Сколько итога агента показывать в Telegram. Сообщение держит 4096 знаков, и
# туда же идут проверки, предупреждения и ссылка.
SUMMARY_SHOWN = 1800


def clip(text: str, limit: int = SUMMARY_SHOWN) -> str:
    """Начало текста не длиннее limit, обрезанное по границе строки.

    Начало, а не хвост: агент сначала пишет, что сделал. Граница строки — чтобы
    отчёт не кончался висящим «-» или словом пополам.
    """
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    return text[:cut if cut > 0 else limit].rstrip() + "\n… (дальше — в описании PR)"


# Предел сообщения Telegram. Длиннее он не режет, а отвергает целиком — вместе с кнопкой.
MESSAGE_LIMIT = 4096


def _units(text: str) -> int:
    """Длина, как её считает Telegram: в знаках UTF-16, эмодзи занимает два."""
    return len(text.encode("utf-16-le")) // 2


def fit_message(text: str, limit: int = MESSAGE_LIMIT) -> str:
    """Ужать до предела, вырезав середину: в начале — о какой задаче речь, в конце —
    исход проверок и ссылка на PR, а подробности есть в самом PR."""
    if _units(text) <= limit:
        return text
    cut = "\n\n…(середина вырезана, полностью — в PR)…\n\n"
    room = limit - _units(cut)
    head = text[:room // 3]
    while _units(head) > room // 3:
        head = head[:-1]
    tail = text[-(room - room // 3):]
    while _units(tail) > room - room // 3:
        tail = tail[1:]
    return head + cut + tail


def format_result(task: Task, res: Result) -> str:
    if getattr(res, "cancelled", False):
        return f"🛑 Задача #{task.issue_number} отменена\n{task.title}"
    if getattr(res, "nothing_to_do", False):
        return (f"ℹ️ Задача #{task.issue_number}: менять было нечего\n\n{res.error[:1500]}\n\n"
                f"Повторять не буду. Если правка всё-таки нужна: /retry {task.issue_number} "
                "или новая задача с другими словами.")
    if not res.ok:
        return f"❌ Задача #{task.issue_number} не выполнена\n\n{res.error[:1500]}"
    tests = testcount.check_line(res.tests_passed, getattr(res, "tests_ran", None),
                                 res.tests_output or "", getattr(res, "site_check", False))
    tests += {True: "", False: " — Merge заблокирован, смотри PR",
              None: " — Merge заблокирован, проверь руками"}[res.tests_passed]
    if res.tests_passed is not True and res.tests_output:
        tests += "\n\n" + tail_lines(res.tests_output, 12)
    if res.gate_touched:
        shown = "\n".join(f"  • {x}" for x in res.gate_touched[:6])
        tests += ("\n🔒 Merge заблокирован: агент тронул проверки или окружение:\n"
                  f"{shown}\nПосмотри diff на GitHub и смёржи там, если всё честно.")
    if res.unmet:
        shown = "\n".join(f"  • {x}" for x in res.unmet[:6])
        tests += ("\n📋 Merge заблокирован: агент сам отметил незакрытые пункты задачи:\n"
                  f"{shown}\nЛибо доформулируй задачу, либо прими как есть на GitHub.")
    elif not res.checklist:
        tests += ("\n📋 Merge заблокирован: агент не отчитался по пунктам задачи, "
                  "поэтому неизвестно, сделано ли всё. Проверь diff руками.")
    warn = "".join(f"\n⚠️ {w}" for w in res.warnings)
    sha = f"\nкоммит {res.head_sha[:7]}" if res.head_sha else ""
    return (f"✅ Задача #{task.issue_number} готова\n{task.title}\n\n"
            f"{clip(res.summary)}\n\n{tests}{warn}{sha}\nPR: {res.pr_url}")


# Сколько живёт одобрение. Кнопка Merge переживает перезапуск бота, а значит может
# пролежать в чате неделю: нажатие через неделю — это решение, принятое не по тому
# коду, который видел владелец.
# Единственное место, где перечислены действия кнопок. Тест сверяет с ним то,
# что реально уезжает в callback_data.
BUTTONS = r"^(merge|close|plan|noplan):\d+$"

APPROVAL_TTL = 24 * 3600


def block_reason(res: Result) -> str:
    """Почему Merge заблокирован: в журнал, чтобы метрика знала причину."""
    reasons = []
    if res.tests_passed is not True:
        reasons.append("проверки не зелёные")
    if res.gate_touched:
        reasons.append("тронут гейт")
    if not res.checklist:
        reasons.append("нет отчёта по пунктам")
    elif res.unmet:
        reasons.append("незакрытые пункты")
    if res.rollback_unconfirmed:
        reasons.append("откат правок не подтверждён")
    if not res.head_sha:
        reasons.append("нет проверенного коммита")
    return ", ".join(reasons) or "заблокирован"


def pr_buttons(res: Result, approval_id: int | None = None) -> InlineKeyboardMarkup | None:
    """Merge показываем только если мёржить безопасно (res.mergeable). Закрыть можно всегда.

    В callback_data едет короткий id записи о PR, а не его номер: номера PR у разных
    проектов совпадают, и по одному номеру кнопка не знает, чей PR она закрывает.
    """
    if not (res.ok and res.pr_number and approval_id):
        return None
    row = []
    if res.mergeable:
        row.append(InlineKeyboardButton("✅ Merge", callback_data=f"merge:{approval_id}"))
    row.append(InlineKeyboardButton("✖️ Закрыть", callback_data=f"close:{approval_id}"))
    return InlineKeyboardMarkup([row])


class OfficeBot:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.gh = GitHub(cfg.github_token, cfg.github_repo)
        # Состояние живёт в SQLite: очередь, попытки и одобренные PR переживают перезапуск
        self.store = Store(cfg.workspace / "office.db")
        # По исполнителю на слот, у каждого своя рабочая копия. Планировщик
        # работает в слоте 0 и делит с ним замок: он читает тот же репозиторий.
        self.workers = [Worker(cfg, self.gh, self.store.test_cmd, slot=i,
                               form_action=self.store.form_action,
                               project_mode=self.store.mode,
                               approved_images=self.store.approved_images,
                               project_base=self.base_of,
                               add_spend=self.store.add_spend)
                        for i in range(cfg.parallel)]
        self.running: dict[int, tuple[Task, Worker]] = {}
        self.exhausted: list[int] = []  # задачи, исчерпавшие лимит попыток
        self._issues_polled = time.time()  # v54: при старте задачи и так берёт recover
        self._pr_wait: dict[str, tuple[float, int | None, int]] = {}  # v52
        self._pr_wait_told: set[tuple[str, int]] = set()
        self._update_announced = False  # v50: просьба выйти ради обновления замечена
        self._jobs: set[asyncio.Task] = set()  # идущие задачи, чтобы дождаться их при остановке
        self.poll_interval = 1.0
        self._lost_claim = False    # claim мог записаться, а ответ не дойти
        self._stall_warned = False  # про остановку говорим один раз, не каждую секунду
        self._spend_warned = ""     # день, за который уже сказали про потолок
        self._ram_warned = False    # уже сказали, что памяти не хватает
        self._cleanup_warned = False  # уже сказали, что остановка прошлого агента не подтверждена
        self._ram_unknown = 0       # сколько замеров памяти подряд не удались
        self._ram_unknown_warned = False
        self._loop_task = None
        self._beat_task = None
        self._last_tick = time.time()
        self.started = time.monotonic()
        self.owner = filters.User(user_id=cfg.owner_id)

    def build(self) -> Application:
        app = (Application.builder().token(self.cfg.telegram_token)
               .post_init(self._start).post_stop(self._stop).build())
        app.add_handler(CommandHandler(["start", "help"], self.cmd_help, filters=self.owner))
        app.add_handler(CommandHandler("task", self.cmd_task, filters=self.owner))
        app.add_handler(CommandHandler("queue", self.cmd_queue, filters=self.owner))
        app.add_handler(CommandHandler("ping", self.cmd_ping, filters=self.owner))
        app.add_handler(CommandHandler("status", self.cmd_status, filters=self.owner))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel, filters=self.owner))
        app.add_handler(CommandHandler("projects", self.cmd_projects, filters=self.owner))
        app.add_handler(CommandHandler("project", self.cmd_project, filters=self.owner))
        app.add_handler(CommandHandler("auto", self.cmd_auto, filters=self.owner))
        app.add_handler(CommandHandler("plan", self.cmd_plan, filters=self.owner))
        app.add_handler(CommandHandler("form", self.cmd_form, filters=self.owner))
        app.add_handler(CommandHandler("mode", self.cmd_mode, filters=self.owner))
        app.add_handler(CommandHandler("images", self.cmd_images, filters=self.owner))
        app.add_handler(CommandHandler("verify", self.cmd_verify, filters=self.owner))
        app.add_handler(CommandHandler("log", self.cmd_log, filters=self.owner))
        app.add_handler(CommandHandler("health", self.cmd_health, filters=self.owner))
        app.add_handler(CommandHandler("journal", self.cmd_journal, filters=self.owner))
        app.add_handler(CommandHandler("retry", self.cmd_retry, filters=self.owner))
        app.add_handler(CommandHandler("brief", self.cmd_brief, filters=self.owner))
        app.add_handler(CommandHandler("stats", self.cmd_stats, filters=self.owner))
        # Фильтр обязан покрывать все callback_data, которые мы рисуем на кнопках.
        # Что сюда не попало, библиотека молча выбрасывает: ни ошибки, ни записи в
        # журнале — кнопка просто не работает. Так и случилось с планом.
        app.add_handler(CallbackQueryHandler(self.on_button, pattern=BUTTONS))
        # Последним: сработает только если ни один CommandHandler выше не узнал
        # команду. Вставленная из переписки строка приходит с разметкой «код», и
        # Telegram не помечает её как команду — бот молчал, и было не понять,
        # кто сломался. Молчание здесь хуже любого ответа.
        app.add_handler(MessageHandler(
            filters.TEXT & filters.Regex(r"^\s*/") & self.owner, self.on_unknown_command))
        app.add_error_handler(self.on_error)
        return app

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Упавшая команда обязана сказать об этом владельцу, а не только в лог.

        Обрыв связи при опросе Telegram — не команда. Он приходит без update,
        чаще всего когда ноутбук просыпается, и библиотека переподключается
        сама. Раньше он писался как «Команда упала» с трассировкой на сто строк,
        а попытка сообщить владельцу падала следом — сети-то нет. Три таких
        записи за вечер, и ни одной настоящей команды.
        """
        if is_connection_blip(update, context.error):
            logger.warning("Связь с Telegram прервалась (%s), переподключаюсь сам",
                           type(context.error).__name__)
            return
        logger.exception("Команда упала", exc_info=context.error)
        chat = getattr(getattr(update, "effective_chat", None), "id", None)
        try:
            await context.bot.send_message(chat or self.cfg.owner_id,
                                           "\u26a0\ufe0f Команда не выполнена.\n"
                                           + explain(context.error))
        except Exception:
            logger.exception("Не смог сообщить владельцу об ошибке")

    def active_repo(self) -> str:
        """Репозиторий, к которому относятся задачи без явного проекта."""
        row = self.store.active_project()
        return row["repo"] if row is not None else self.cfg.github_repo

    async def enqueue(self, task: Task) -> bool:
        """False, если такая задача уже стоит в очереди или выполняется."""
        return await asyncio.to_thread(
            self.store.add, task.issue_number, task.title, task.body,
            task.repo, task.base_branch)

    async def recover(self) -> list[int]:
        """Вернуть в работу то, что прервалось. Сначала своя база, потом GitHub."""
        self.exhausted = []
        restored = [issue for _repo, issue in
                    await asyncio.to_thread(self.store.requeue_stuck)]
        # Ветку берём вместе с репозиторием. Пустая откатывается к .env, а там
        # лежит ветка совсем другого проекта: задача падала на `git fetch origin
        # <чужая ветка>` ещё до агента. /task этим не страдал, потому что ветку
        # передаёт, и дефект дождался первой задачи, вошедшей через recover.
        restored += await self.pull_new_issues()
        return sorted(set(restored))

    async def pull_new_issues(self) -> list[int]:
        """Issue с меткой agent активного проекта, о которых база ещё не знает (v54).

        Раньше это делалось только при старте: задачи, заведённые прямо в GitHub
        (руками, самоулучшением, чужим скриптом), лежали до перезапуска бота —
        на konsept-frisor шесть задач час ждали, пока кто-то перезапустит бота.
        """
        restored: list[int] = []
        repo, base, _ = self.current_project()
        issues = await offthread.run(self.gh.open_agent_issues, "agent", repo,
                                     what="чтение задач из GitHub",
                                     limit=offthread.NETWORK_LIMIT)
        for i in issues:
            task = Task(i["number"], i["title"], i["body"], repo=repo,
                        base_branch=base)
            if self.store.known(repo, task.issue_number):
                if self.store.exhausted(repo, task.issue_number):
                    self.exhausted.append(task.issue_number)
                continue  # про эту задачу база знает, её судьбу решает она
            # Номера issue у проектов совпадают: PR ищем в репозитории задачи,
            # а не в том, что записан в .env.
            branch = (task.branch if repo == self.cfg.github_repo
                      else f"{repo}:{task.branch}")
            if await asyncio.to_thread(self.gh.has_open_pr, branch):
                continue
            if await self.enqueue(task):
                restored.append(task.issue_number)
        return sorted(set(restored))

    ISSUE_POLL_EVERY = 120.0

    async def _poll_issues(self, app) -> None:
        """Раз в ISSUE_POLL_EVERY — новые задачи из GitHub. Сбой не роняет цикл."""
        now = time.time()
        if now - self._issues_polled < self.ISSUE_POLL_EVERY:
            return
        self._issues_polled = now
        try:
            new = await self.pull_new_issues()
        except Exception:  # noqa: BLE001 — GitHub недоступен: попробуем в следующий раз
            logger.warning("Не прочитал новые задачи из GitHub", exc_info=True)
            return
        if new:
            try:
                await app.bot.send_message(
                    self.cfg.owner_id,
                    "📥 Новые задачи из GitHub в очереди: " + ", ".join(f"#{n}" for n in new))
            except Exception:  # noqa: BLE001
                logger.exception("Не сообщил о новых задачах")

    async def _start(self, app: Application) -> None:
        notes = []
        try:
            # Без этого в Telegram нет кнопки «/», и команды надо помнить наизусть
            # либо вставлять откуда-то — а вставка несёт разметку, и тогда бот
            # молчит, потому что видит текст, а не команду.
            await app.bot.set_my_commands([BotCommand(n, d) for n, d in menu_commands()])
        except Exception as e:  # noqa: BLE001 — без меню бот работает, просто неудобно
            logger.warning("Не удалось обновить меню команд: %s", e)
        if self.cfg.sandbox != "docker":
            notes.append("⚠️ Песочница выключена: агент и тесты работают прямо на компьютере. "
                         "Включи AGENT_SANDBOX=docker, когда поставишь Docker.")
        try:
            restored = await self.recover()
            if restored:
                notes.append("♻️ Вернул в очередь: " + ", ".join(f"#{n}" for n in restored))
            if self.exhausted:
                notes.append("⛔ Пропустил, кончились попытки: "
                             + ", ".join(f"#{n}" for n in self.exhausted))
        except Exception as e:  # noqa: BLE001 — бот должен стартовать даже без GitHub
            notes.append(f"⚠️ Не смог восстановить очередь: {e}")
        try:
            await app.bot.send_message(self.cfg.owner_id,
                                       "🟢 AI Office запущен\n" + "\n".join(notes))
        except Exception as e:  # noqa: BLE001 — без стартового сообщения бот всё равно работает
            logger.warning("Не отправилось стартовое сообщение: %s", e)
            print(f"⚠️ Не смог написать владельцу (OWNER_TELEGRAM_ID={self.cfg.owner_id}): {e}\n"
                  "   Открой чат со своим ботом в Telegram и нажми Start, "
                  "а id проверь у @userinfobot.\n"
                  "   Бот продолжает работать и ждёт команд.")
        # Держим ссылку, чтобы при остановке цикл дождались, а не бросили на полуслове.
        # Именно об этом предупреждает PTB: задача, созданная до запуска приложения,
        # сама по себе не дожидается — исключения из неё, вопреки первому впечатлению,
        # обработчик ошибок видит, а вот корректного завершения не было.
        # asyncio, а не app.create_task: тот на этапе post_init ругается, что
        # приложение ещё не запущено. Дожидается цикла _stop, ошибки шагов цикл
        # ловит сам — от PTB здесь нужно было только одно, и он этого не давал.
        self._loop_task = asyncio.create_task(self._loop(app), name="office-loop")
        self._beat_task = asyncio.create_task(self._beat_loop(), name="office-heartbeat")

    async def _stop(self, _app: Application) -> None:
        """Остановить цикл задач по-человечески: попросить и дождаться.

        Идущие задачи ждём тоже: брошенная на полуслове оставляет за собой ветку,
        процесс агента и запись «в работе», которую потом некому снять.
        """
        if self._jobs:
            await asyncio.gather(*list(self._jobs), return_exceptions=True)
        beat_task, self._beat_task = self._beat_task, None
        if beat_task is not None and not beat_task.done():
            beat_task.cancel()
        task = self._loop_task
        self._loop_task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 — бот всё равно завершается
            logger.exception("Цикл задач завершился с ошибкой")

    async def cmd_help(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(HELP)

    async def cmd_task(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        title, body = parse_task_text(update.message.text or "")
        if not title:
            await update.message.reply_text("Напиши задачу: /task Добавить кнопку «Назад»")
            return
        repo, base, _ = self.current_project()
        issue = await asyncio.to_thread(self.gh.create_issue, title, body, repo)
        await self.enqueue(Task(issue["number"], title, body, repo=repo, base_branch=base))
        await update.message.reply_text(
            f"📝 Issue #{issue['number']} в {repo}, в очереди: {self.store.pending()}\n"
            f"{issue['url']}")

    async def cmd_queue(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        now = f"#{self.current.issue_number} {self.current.title}" if self.current else "ничего"
        await update.message.reply_text(f"Сейчас: {now}\nВ очереди: {self.store.pending()}")

    @property
    def worker(self) -> Worker:
        """Исполнитель слота 0. В нём же работает планировщик: папка у них общая."""
        return self.workers[0]

    @worker.setter
    def worker(self, value: Worker) -> None:
        self.workers[0] = value

    @property
    def current(self) -> Task | None:
        """Первая из идущих задач. Для случая одного исполнителя — просто текущая."""
        for task, _worker in self.running.values():
            return task
        return None

    def free_worker(self) -> Worker | None:
        """Свободный исполнитель, если он есть."""
        busy = {id(w) for _t, w in self.running.values()}
        return next((w for w in self.workers if id(w) not in busy), None)

    def current_project(self) -> tuple[str, str, bool]:
        """Репозиторий, ветка и признак автономности. Без проектов — то, что в .env."""
        row = self.store.active_project()
        if row is None:
            return self.cfg.github_repo, self.cfg.base_branch, False
        return row["repo"], row["base_branch"], bool(row["autonomous"])

    def self_repo(self, repo: str) -> bool:
        """Репозиторий самого бота. Его агент правит под присмотром, без автомержа."""
        return repo.lower() == self.cfg.github_repo.lower()

    async def cmd_projects(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        rows = self.store.projects()
        if not rows:
            await update.message.reply_text(
                f"Проектов нет, работаю с {self.cfg.github_repo} из .env.\n"
                "Добавить: /project owner/repo")
            return
        lines = []
        for r in rows:
            mark = "▶️" if r["active"] else "  "
            auto = " · авто" if r["autonomous"] else ""
            lines.append(f"{mark} {r['repo']} ({r['base_branch']}){auto}")
        await update.message.reply_text("\n".join(lines))

    async def cmd_project(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        parts = (update.message.text or "").split()[1:]
        if not parts:
            repo, base, auto = self.current_project()
            await update.message.reply_text(
                f"Сейчас: {repo} ({base}){' · авто' if auto else ''}")
            return
        repo = parts[0]
        base = parts[1] if len(parts) > 1 else "main"
        if not valid_repo(repo):
            await update.message.reply_text("Нужен формат owner/repo, например lymarartem/site")
            return
        try:
            await asyncio.to_thread(self.gh.check_access, repo)
        except GitHubError as e:
            await update.message.reply_text(
                f"❌ Не беру {repo} в работу.\n{explain(e)}")
            return
        await asyncio.to_thread(self.store.add_project, repo, base)
        await asyncio.to_thread(self.store.set_active, repo)
        await update.message.reply_text(f"✅ Работаю над {repo}, ветка {base}")

    async def cmd_plan(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Разложить просьбу на задачи. Ничего не создаёт без кнопки.

        Задачи не запускаются и этим шагом: созданные issue подхватит обычный
        цикл, как если бы ты завёл их руками.
        """
        text = update.message.text or ""
        parts = text.split(maxsplit=1)
        request = parts[1].strip() if len(parts) > 1 else ""
        if not request:
            await update.message.reply_text(
                "Напиши, что нужно сделать, человеческим языком.\n"
                "Например: /plan сделай лендинг для кофейни с формой заказа")
            return
        # Планировщик работает в слоте 0 и делит с ним рабочую копию. Занятость
        # других слотов ему не мешает: у них свои папки.
        if self.worker.busy or any(w is self.worker for _t, w in self.running.values()):
            await update.message.reply_text(
                "Сейчас агент занят. Подожди или сними задачу: /cancel")
            return

        repo = self.active_repo()
        await update.message.reply_text(f"🧠 Думаю над планом по {repo}. Это пара минут.")
        try:
            found, why = await self.worker.plan(request, repo)
        except Exception as e:  # noqa: BLE001
            logger.exception("Планирование не удалось")
            await update.message.reply_text("⚠️ Не вышло составить план.\n" + explain(e))
            return
        if why:
            await update.message.reply_text("⚠️ " + why)
            return

        plan_id = await offthread.run(
            self.store.remember_plan, repo, request,
            json.dumps([{"title": p.title, "body": p.body} for p in found]),
            what="сохранение плана")
        await update.message.reply_text(
            redact(planner.as_message(request, found)),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"✅ Создать {len(found)}",
                                     callback_data=f"plan:{plan_id}"),
                InlineKeyboardButton("✖️ Отмена", callback_data=f"noplan:{plan_id}"),
            ]]))

    async def cmd_verify(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Чем проверять активный проект. Без аргументов — показывает, что выбрано."""
        repo = self.active_repo()
        text = (update.message.text or "")
        cmd = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if cmd:
            if cmd in ("auto", "авто", "-"):
                await asyncio.to_thread(self.store.set_test_cmd, repo, "")
                await update.message.reply_text(
                    f"🔍 {repo}: определяю проверку сама по репозиторию.")
                return
            await asyncio.to_thread(self.store.set_test_cmd, repo, cmd)
            await update.message.reply_text(f"🔍 {repo}: проверяю командой `{cmd}`",
                                            parse_mode="Markdown")
            return
        chosen = await asyncio.to_thread(self.store.test_cmd, repo)
        if chosen:
            await update.message.reply_text(
                f"🔍 {repo}: проверяю командой `{chosen}`\n"
                "Сменить: /verify <команда>. Вернуть автоопределение: /verify auto",
                parse_mode="Markdown")
            return
        folder = self.cfg.workspace / "repos" / repo_slug(repo)
        found = detect(folder) if folder.exists() else None
        await update.message.reply_text(
            f"🔍 {repo}: {describe(found)}\n"
            "Задать свою: /verify <команда>")

    async def cmd_form(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Куда сайт активного проекта отправляет заявки. Без аргумента — показать."""
        repo = self.active_repo()
        parts = (update.message.text or "").split(maxsplit=1)
        url = parts[1].strip() if len(parts) > 1 else ""
        if url in ("-", "off", "нет"):
            await asyncio.to_thread(self.store.set_form_action, repo, "")
            await update.message.reply_text(f"📮 {repo}: адрес заявок убран. "
                                            "Формы агент делать не будет.")
            return
        if url:
            if not url.lower().startswith("https://") or " " in url:
                await update.message.reply_text(
                    "📮 Нужен адрес вида https://… — его даёт сервис приёма форм "
                    "после регистрации. Статический сайт сам заявку не примет.")
                return
            await asyncio.to_thread(self.store.set_form_action, repo, url)
            await update.message.reply_text(
                f"📮 {repo}: заявки с сайта уходят на {url}\n"
                "Проверь сам одну тестовую отправку после публикации: агент её не видит.",
                disable_web_page_preview=True)
            return
        current = await asyncio.to_thread(self.store.form_action, repo)
        await update.message.reply_text(
            f"📮 {repo}: " + (f"заявки уходят на {current}" if current else
                             "адреса для заявок нет — формы агент не делает.")
            + "\nЗадать: /form https://…  Убрать: /form -",
            disable_web_page_preview=True)

    async def cmd_mode(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Режим активного проекта. Его ставит только владелец: агент в этой команде
        не участвует, а страница сайта на него не влияет."""
        repo = self.active_repo()
        parts = (update.message.text or "").split()[1:]
        if parts:
            mode = parts[0].upper()
            if mode not in ("DEMO", "STAGING", "PRODUCTION"):
                await update.message.reply_text("⚙️ Режим: DEMO, STAGING или PRODUCTION.")
                return
            await asyncio.to_thread(self.store.set_mode, repo, mode)
        current = await asyncio.to_thread(self.store.mode, repo)
        await update.message.reply_text(
            f"⚙️ {repo}: режим {current}\n"
            "DEMO — закрытый макет: форма с data-demo допустима.\n"
            "STAGING — форма обязана работать, у картинок паспорт с SHA-256.\n"
            "PRODUCTION — как STAGING, плюс картинки подтверждены тобой (/images ok).\n"
            "Сменить: /mode PRODUCTION")

    async def cmd_images(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Картинки клона проекта с хешами. `/images ok` подтверждает именно эти файлы."""
        from office import webcheck
        repo = self.active_repo()
        folder = self.cfg.workspace / "repos" / repo_slug(repo)
        if not folder.exists():
            await update.message.reply_text("🖼 Клона проекта ещё нет: сначала задача.")
            return
        found = []
        for dirpath, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if d not in webcheck.SKIP_DIRS | webcheck.EXAMPLE_DIRS]
            for name in files:
                if name.lower().endswith(webcheck.RASTER):
                    path = Path(dirpath) / name
                    found.append((path.relative_to(folder).as_posix(),
                                  webcheck.file_sha256(path)))
        found.sort()
        parts = (update.message.text or "").split()[1:]
        if parts and parts[0].lower() == "ok":
            await asyncio.to_thread(self.store.set_approved_images, repo,
                                    [sha for _, sha in found])
            await update.message.reply_text(
                f"🖼 {repo}: подтверждено картинок — {len(found)}. Посмотри их сам: "
                "бот не знает, чьи это права, он помнит только твой ответ.")
            return
        approved = await asyncio.to_thread(self.store.approved_images, repo)
        lines = [f"{'✅' if sha in approved else '❔'} {rel} — {sha[:12]}"
                 for rel, sha in found]
        await update.message.reply_text(
            f"🖼 {repo}: " + (f"картинок {len(found)}\n" + "\n".join(lines) if found
                             else "растровых картинок нет") + "\nПодтвердить все: /images ok")

    async def cmd_auto(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        parts = (update.message.text or "").split()[1:]
        repo, _base, auto = self.current_project()
        if not parts:
            await update.message.reply_text(
                f"{repo}: автомерж {'включён' if auto else 'выключен'}. /auto on|off")
            return
        want = parts[0].lower() in ("on", "вкл", "1", "true")
        if want and self.self_repo(repo):
            await update.message.reply_text(
                "Для репозитория самого бота автомерж не включаю: сломанный PR в worker.py "
                "убьёт систему целиком. Заведи проект сайта через /project.")
            return
        if self.store.active_project() is None:
            await asyncio.to_thread(self.store.add_project, repo, _base)
            await asyncio.to_thread(self.store.set_active, repo)
        await asyncio.to_thread(self.store.set_autonomous, repo, want)
        await update.message.reply_text(
            f"{repo}: автомерж {'включён — зелёные PR уйдут в ветку сами' if want else 'выключен'}")

    async def cmd_ping(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("pong")

    async def cmd_log(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        parts = (update.message.text or "").split()[1:]
        if parts and parts[0].lstrip("#").isdigit():
            issue = int(parts[0].lstrip("#"))
            rows = await asyncio.to_thread(self.store.history, self.active_repo(), issue)
            head = f"Журнал #{issue}"
        else:
            rows = await asyncio.to_thread(self.store.recent_events)
            head = "Последние события"
        if not rows:
            await update.message.reply_text(f"{head}: пусто.")
            return
        lines = [head]
        for r in rows:
            when = time.strftime("%d.%m %H:%M", time.localtime(r["at"]))
            issue_mark = "" if "issue" not in r.keys() else f" #{r['issue']}"
            detail = (r["detail"] or "").replace("\n", " ")[:90]
            lines.append(f"{when}{issue_mark} · {r['kind']}" + (f" · {detail}" if detail else ""))
        await update.message.reply_text("\n".join(lines)[:3500])

    async def cmd_brief(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Бланк задачи на сайт или магазин — отдельным сообщением, чтобы копировался целиком."""
        args = getattr(ctx, "args", None) or []
        shop = bool(args) and args[0].lower().startswith("магазин")
        await update.message.reply_text(BRIEF_INTRO)
        await update.message.reply_text(SHOP_BRIEF if shop else BRIEF)

    async def cmd_stats(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Как система справляется по последним задачам."""
        args = ctx.args or []
        limit = int(args[0]) if args and args[0].isdigit() and 0 < int(args[0]) <= 200 else 20
        data = await offthread.run(self.store.stats, limit, what="сводка по задачам")
        if not data.get("всего"):
            await update.message.reply_text("Задач ещё не было — считать нечего.")
            return
        facts = await offthread.run(self.store.task_facts, limit, what="события задач")
        lines = [metrics.report(metrics.compute(facts)), "",
                 "Техническое:",
                 f"Попыток на задачу: {data['попыток на задачу']}",
                 f"Пик памяти: {data['пик памяти, МБ']} МБ",
                 f"Потрачено сегодня: ${self.store.spent():.2f}"]
        await update.message.reply_text("\n".join(lines))

    async def on_unknown_command(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Текст со слэша, который командой не распознан."""
        text = (update.message.text or "").strip()
        name = text.split()[0].lstrip("/").split("@")[0] if text.split() else ""
        known = {n for n, _ in menu_commands()}
        if name in known:
            await update.message.reply_text(
                f"Вижу «{text}» как обычный текст, а не команду — похоже, строка "
                "вставлена с форматированием. Набери /" + name + " вручную или "
                "выбери из меню по кнопке «/».")
        else:
            await update.message.reply_text(
                f"Не знаю команду «/{name}». Что умею — /help")

    async def cmd_retry(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Повтор задачи, исчерпавшей попытки. Раньше это делалось только правкой базы."""
        args = (ctx.args or [])
        if not args or not args[0].lstrip("#").isdigit():
            await update.message.reply_text("Нужен номер: /retry 12")
            return
        issue = int(args[0].lstrip("#"))
        repo, _base, _auto = self.current_project()
        was = await offthread.run(self.store.retry, repo, issue, what="возврат задачи в очередь")
        if not was:
            await update.message.reply_text(
                f"Задачи #{issue} в базе нет. Список: /queue, история: /log")
        elif was == RUNNING:
            await update.message.reply_text(f"#{issue} прямо сейчас в работе. Отменить: /cancel")
        elif was == QUEUED:
            await update.message.reply_text(f"#{issue} и так в очереди.")
        else:
            await update.message.reply_text(
                f"♻️ #{issue} вернул в очередь, счётчик попыток обнулил.")

    async def cmd_health(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        # Через потолок: именно этот запрос и вставал, а /health — та команда,
        # которой проверяют, жив ли бот. Висящая проверка жизни бесполезна.
        counts = await offthread.run(self.store.counts, what="сводка по задачам")
        repo, base, auto = self.current_project()
        lines = [
            f"Сборка: {version.build()}",
            f"Проект: {repo} ({base}){' · авто' if auto else ''}",
            f"Модель: {self.cfg.agent_model or 'по умолчанию'}"
            + (f" (план {self.cfg.plan_model or '='}, ревью {self.cfg.review_model or '='})"
               if self.cfg.plan_model or self.cfg.review_model else "") + " · "
            f"песочница: {self.cfg.sandbox}",
            f"Аптайм: {human_time(int(time.monotonic() - self.started))}",
            f"Задачи: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "ни одной"),
            f"Рабочая папка: {human_size(folder_size(self.cfg.workspace))}",
            "За сутки: ${:.2f}{}".format(
                self.store.spent(),
                f" из ${self.cfg.daily_limit_usd:.2f}" if self.cfg.daily_limit_usd else ""),
            f"Лог: {self.cfg.workspace / 'office.log'}",
        ]
        if any(getattr(w, "cleanup_unknown", False) for w in self.workers):
            lines.append("⛔ Остановку прошлого агента подтвердить не удалось: новых задач не беру")
        if stuck := offthread.abandoned():
            lines.append(f"⚠️ Брошенных шагов: {stuck} (поток не отпущен)")
        if cloud := cloud_folder(self.cfg.workspace):
            lines.append(f"⚠️ Рабочая папка внутри «{cloud}»: синхронизация держит "
                         "файлы и ломает уборку. Вынеси её через WORKSPACE_DIR.")
        if self.current:
            lines.append(f"Сейчас: #{self.current.issue_number} · {self.worker.step or 'работаю'}")
        await update.message.reply_text("\n".join(lines))

    async def cmd_journal(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Последние заметки журнала текущего проекта: то же, что видит агент."""
        repo, _, _ = self.current_project()
        picked = await offthread.run(journal.tail, self.cfg.workspace, repo,
                                     journal.SHOW_ENTRIES, what="журнал проекта")
        if not picked:
            await update.message.reply_text(f"📓 В журнале {repo} пока пусто: "
                                            "заметка появится после первой задачи.")
            return
        text = f"📓 Журнал {repo}, последние {len(picked)}:\n\n" + "\n\n".join(picked)
        # Лимит сообщения Telegram — 4096 знаков; режем старые заметки, а не середину.
        while len(text) > 4000 and len(picked) > 1:
            picked = picked[1:]
            text = f"📓 Журнал {repo}, последние {len(picked)}:\n\n" + "\n\n".join(picked)
        await update.message.reply_text(text[:4000], disable_web_page_preview=True)

    async def cmd_status(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.running:
            await update.message.reply_text(
                f"Сейчас ничего не делаю.\nВ очереди: {self.store.pending()}")
            return
        limit = human_time(self.cfg.agent_timeout)
        if len(self.running) > 1:
            lines = [f"⚙️ Идёт задач: {len(self.running)} из {self.cfg.parallel}"]
            for task, worker in self.running.values():
                lines.append(f"#{task.issue_number}: {task.title}")
                lines.append(f"   {worker.step or 'работаю'} · "
                             f"{human_time(worker.elapsed())} (предел {limit})")
            lines.append(f"В очереди ещё: {self.store.pending()}")
            await update.message.reply_text("\n".join(lines))
            return
        task, worker = next(iter(self.running.values()))
        tries = self.store.attempts(task.repo or self.cfg.github_repo, task.issue_number)
        step = worker.step or "работаю"
        lines = [f"⚙️ #{task.issue_number}: {task.title}",
                 f"Этап: {step}",
                 f"Идёт: {human_time(worker.elapsed())} (предел {limit})",
                 f"В очереди ещё: {self.store.pending()}"]
        if tries:
            lines.append(f"Попытка: {tries + 1} из {self.store.limit}")
        lines.append("Отменить: /cancel")
        await update.message.reply_text("\n".join(lines))

    async def cmd_cancel(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.running:
            await update.message.reply_text("Сейчас нечего отменять.")
            return
        args = ctx.args or []
        if args:
            asked = args[0].lstrip("#")
            if not asked.isdigit() or int(asked) not in self.running:
                idle = ", ".join(f"#{n}" for n in self.running)
                await update.message.reply_text(f"Сейчас идут: {idle}. Какую снять?")
                return
            number = int(asked)
        elif len(self.running) > 1:
            # Снять «ту самую» наугад — значит однажды убить не ту. Спрашиваем.
            idle = ", ".join(f"#{n}" for n in self.running)
            await update.message.reply_text(
                f"Идёт несколько задач: {idle}. Какую снять? Например: /cancel {next(iter(self.running))}")
            return
        else:
            number = next(iter(self.running))
        worker = self.running[number][1]
        if worker.cancel():
            await update.message.reply_text(f"🛑 Останавливаю #{number}…")
        else:
            await update.message.reply_text(
                f"#{number} сейчас между шагами, остановлю на следующем.")

    def approval_expired(self, row, now: float | None = None) -> bool:
        return (now or time.time()) - row["created_at"] > APPROVAL_TTL

    async def on_plan_button(self, q, action: str, plan_id: int) -> None:
        """Кнопка под планом: создать предложенные задачи или забыть их.

        Создание — единственное место, где план что-то меняет снаружи, и
        происходит оно только здесь, по нажатию владельца.
        """
        row = await offthread.run(self.store.plan, plan_id, what="чтение плана")
        if row is None:
            await q.answer("Этот план уже отработал или был отменён.", show_alert=True)
            await q.edit_message_reply_markup(None)
            return
        if action == "noplan":
            await offthread.run(self.store.drop_plan, plan_id, what="отмена плана")
            await q.edit_message_reply_markup(None)
            await q.answer("Отменил, ничего не создал.")
            return

        repo = row["repo"]
        # Созданную задачу мало завести в GitHub, её надо положить в очередь:
        # GitHub опрашивается только при старте, и до перезапуска цикл её не
        # увидит. Ровно так и делает /task.
        # Ветку берём у того проекта, к которому относится план, а не у текущего
        # активного: между показом списка и нажатием кнопки его могли переключить.
        base = next((r["base_branch"] for r in self.store.projects() if r["repo"] == repo),
                    self.cfg.base_branch)
        items = [planner.Proposal(**d) for d in json.loads(row["proposals"])]
        made, failed = [], []
        for item in items:
            try:
                issue = await offthread.run(self.gh.create_issue, item.title, item.body,
                                            repo, what="создание задачи",
                                            limit=offthread.NETWORK_LIMIT)
                await self.enqueue(Task(issue["number"], item.title, item.body,
                                        repo=repo, base_branch=base))
                made.append(f"#{issue['number']} {item.title}")
            except Exception as e:  # noqa: BLE001
                # Частичный провал не отменяет созданного: те задачи уже в GitHub,
                # и молчать о них нельзя — цикл их подхватит.
                failed.append(f"{item.title}: {explain(e)}")
        # План забываем, только если он что-то создал: иначе повторное нажатие
        # создало бы задачи второй раз. А полный провал плана не отменяет —
        # обычно это чинится снаружи (права токена), и заставлять владельца
        # платить за новое планирование незачем. Кнопка остаётся живой.
        if made:
            await offthread.run(self.store.drop_plan, plan_id, what="закрытие плана")

        note = [f"Создано задач: {len(made)} из {len(items)} в {repo}", *made]
        if failed:
            note += ["", "Не получилось:", *failed]
        if not made:
            note += ["", "План сохранён — почини причину и нажми кнопку ещё раз."]
        if made:
            await q.edit_message_reply_markup(None)
        await q.answer(f"Создано: {len(made)}")
        await q.message.reply_text(redact("\n".join(note)))

    async def on_button(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if q.from_user.id != self.cfg.owner_id:
            await q.answer("Нет доступа", show_alert=True)
            return
        action, num = q.data.split(":")
        if action in ("plan", "noplan"):
            await self.on_plan_button(q, action, int(num))
            return
        # В callback_data лежит id записи о PR: по нему и только по нему известно,
        # в каком репозитории этот PR и какой коммит был одобрен.
        row = self.store.approval(int(num))
        if row is None:
            await q.answer("Эта кнопка уже ни к чему не ведёт — запись о PR потерялась.",
                           show_alert=True)
            return
        repo, pr, sha = row["repo"], row["pr"], row["sha"] or None
        if action == "merge" and not sha:
            await q.answer("Merge только для PR с зелёными тестами. Проверь и смёржи на GitHub.",
                           show_alert=True)
            return
        if action == "merge" and self.approval_expired(row):
            self.store.drop_approval(row["id"])
            await q.answer(f"Одобрению больше {human_time(APPROVAL_TTL)}, оно просрочено. "
                           "Проверь PR заново.", show_alert=True)
            await q.edit_message_reply_markup(None)
            return
        try:
            if action == "merge":
                merged = await asyncio.to_thread(self.gh.merge_pr, pr, sha, repo)
                note = f"🟢 PR #{pr} смёржен в {repo} (коммит {sha[:7]})"
                self.note_outcome(repo, row["issue"], MERGED, f"PR #{pr} кнопкой")
                if row["site"]:
                    self.announce_site(q.get_bot(), repo, merged)
            else:
                await asyncio.to_thread(self.gh.close_pr, pr, repo)
                note = f"⚫ PR #{pr} закрыт в {repo}"
                self.note_outcome(repo, row["issue"], PR_CLOSED, f"PR #{pr} закрыт владельцем")
            self.store.drop_approval(row["id"])
        except GitHubError as e:
            if action == "merge" and e.status == 409:
                self.store.drop_approval(row["id"])  # коммит устарел: кнопка больше не годится
                note = (f"⚠️ PR #{pr} в {repo} изменился после проверки, Merge отменён. "
                        "Открой PR и проверь новый код.")
            else:
                note = f"⚠️ Не вышло: {e}"
        except Exception as e:  # noqa: BLE001
            note = f"⚠️ Не вышло: {e}"
        await q.answer()
        await q.edit_message_reply_markup(None)
        await q.message.reply_text(note)

    def note_outcome(self, repo: str, issue, kind: str, detail: str) -> None:
        """Исход PR в журнал для метрик. Сбой записи не должен ломать кнопку."""
        if not issue:
            return  # PR без задачи (запись старого образца): приписать исход некому
        try:
            self.store.record_outcome(repo, int(issue), kind, detail)
        except Exception:  # noqa: BLE001
            logger.exception("Не записался исход %s для #%s", kind, issue)

    async def settle(self, task: Task, res: Result, tg=None):
        """Что делаем с открытым PR: запомнить репозиторий, смёржить или оставить кнопки.

        Репозиторий запоминаем всегда, а не только для зелёного PR: кнопка «Закрыть»
        есть и у красного, и без этой записи она ударит по репозиторию из .env.
        """
        extra, approval_id = "", None
        repo = task.repo or self.cfg.github_repo
        if res.pr_number:
            approval_id = await asyncio.to_thread(self.store.remember_pr, repo,
                                                  res.pr_number, task.issue_number)
        buttons = pr_buttons(res, approval_id)
        if res.ok and res.pr_number:
            self.note_outcome(repo, task.issue_number, PR_OPEN, f"PR #{res.pr_number}")
            if not res.mergeable:
                self.note_outcome(repo, task.issue_number, PR_BLOCKED,
                                  block_reason(res))
        if res.mergeable and tg is not None and self._waits_for_checks(res, repo):
            # v49: в репозитории может быть CI и независимое ревью. Ждём их в фоне,
            # чтобы цикл задач не стоял, и мёржим только при зелёном итоге.
            self.merge_after_checks(tg, task, res, repo, approval_id)
            extra = ("\n\n⏳ Автомерж ждёт проверки GitHub (тесты и ревью). "
                     "Итог пришлю отдельным сообщением.")
            buttons = None
        elif res.mergeable:
            merged = await self.try_auto_merge(task, res, repo)
            if merged is not None:
                extra = "\n\n🤖 Автомерж: PR влит без твоего участия."
                buttons = None
                if res.site_check and tg is not None:
                    self.announce_site(tg, repo, merged)
            else:
                await asyncio.to_thread(self.store.approve, repo, res.pr_number,
                                        res.head_sha, task.issue_number, res.site_check)
        return buttons, extra

    async def send_shots(self, tg, res: Result) -> None:
        """Как сайт выглядит: снимок с телефона и с компьютера одним альбомом.

        Агент вёрстку не видит, отчёт о ней пишет вслепую. Один взгляд на снимок
        честнее абзаца «вёрстка адаптивная». Не отправилось — не беда задачи.
        """
        names = {"phone.png": "телефон", "desktop.png": "компьютер"}
        shots = [p for p in res.shots if Path(p).exists()]
        if not shots:
            return
        try:
            media = [InputMediaPhoto(Path(p).read_bytes(),
                                     caption=f"Так сайт выглядит: {names.get(Path(p).name, '')}")
                     for p in shots]
            await tg.send_media_group(self.cfg.owner_id, media)
        except Exception:  # noqa: BLE001
            logger.exception("Не отправились снимки сайта")

    def announce_site(self, tg, repo: str, commit: str) -> None:
        """Ссылку на сайт — отдельным сообщением, когда GitHub его соберёт.

        Не ждём здесь: сборка идёт до трёх минут, а кнопка и цикл задач не
        должны стоять. Задачу держим в _jobs, чтобы её не съел сборщик мусора
        и чтобы при остановке бота её дождались.
        """
        async def run():
            try:
                text = await pages.follow(self.gh, repo, commit)
                # Без превью: Telegram кэширует его по адресу надолго, и вживую под
                # «Сайт обновлён» показал карточку прошлого клиента — тот же адрес,
                # старая страница. Ссылка честнее любой картинки из кэша.
                await tg.send_message(self.cfg.owner_id, text,
                                      disable_web_page_preview=True)
            except Exception:  # noqa: BLE001 — ссылка не стоит падения бота
                logger.exception("Не смог сообщить ссылку на сайт %s", repo)
        job = asyncio.create_task(run(), name=f"pages-{repo}")
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    PR_WAIT_RECHECK = 60.0  # как часто спрашивать GitHub, влит ли PR, пока ждём

    async def _waits_for_previous_pr(self, app) -> bool:
        """Есть ли у проекта следующей задачи открытый PR агента по другой задаче."""
        nxt = await offthread.run(self.store.peek, what="следующая задача")
        if nxt is None:
            return False
        repo, issue = nxt
        repo = repo or self.cfg.github_repo
        # Только автономный проект: там PR вливается сам, и очередь разойдётся без
        # человека. В ручном режиме владелец сам решает, когда мёржить, и держать
        # ради этого все задачи бот не должен.
        row = await offthread.run(self.store.active_project, what="активный проект")
        if not (row and row["repo"] == repo and row["autonomous"]):
            return False
        now = time.time()
        cached = self._pr_wait.get(repo)
        if cached and now < cached[0] and cached[2] == issue:
            return cached[1] is not None
        try:
            prs = await asyncio.to_thread(self.gh.open_agent_prs, repo)
        except Exception:  # noqa: BLE001 — не знаем, значит не держим очередь
            logger.warning("Не узнал открытые PR %s, беру задачу как раньше", repo)
            prs = []
        others = [(pr, i) for pr, i in prs if i != issue]
        blocker = others[0][0] if others else None
        self._pr_wait[repo] = (now + self.PR_WAIT_RECHECK, blocker, issue)
        if blocker is None:
            self._pr_wait_told.discard((repo, issue))
            return False
        if (repo, issue) not in self._pr_wait_told:
            self._pr_wait_told.add((repo, issue))
            try:
                await app.bot.send_message(self.cfg.owner_id,
                    f"⏸ #{issue} жду: сначала должен влиться PR #{blocker} в {repo}. "
                    "Задачи проекта идут по очереди — каждая строится на предыдущей.")
            except Exception:  # noqa: BLE001 — сообщение не повод ронять цикл
                logger.exception("Не сообщил про ожидание PR")
        return True

    # v49: сколько ждать проверок GitHub перед автомержем. Ревью Claude идёт
    # несколько минут; 20 минут — его собственный предел в workflow.
    CHECKS_TIMEOUT = 20 * 60
    CHECKS_GRACE = 90
    CHECKS_INTERVAL = 20

    def _may_auto_merge(self, res: Result, repo: str) -> bool:
        """Можно ли этот PR вливать без человека (без учёта проверок GitHub)."""
        row = self.store.active_project()
        autonomous = bool(row and row["repo"] == repo and row["autonomous"])
        if not autonomous or self.self_repo(repo):
            return False
        # «Прошли, но сколько — неизвестно» это не подтверждение: сам не мёржим.
        if res.tests_count_unknown:
            logger.info("Автомерж #%s не сделан: число выполненных тестов неизвестно",
                        res.pr_number)
            return False
        # Сайт публикуется сам только с подтверждённой проверкой в браузере:
        # «не смогли проверить» — не повод выкладывать то, чего никто не видел.
        if res.site_check and res.browser != "pass":
            logger.info("Автомерж #%s не сделан: проверка в браузере — %s",
                        res.pr_number, res.browser or "нет")
            return False
        return True

    def _waits_for_checks(self, res: Result, repo: str) -> bool:
        """Ждать ли проверок GitHub. Клиент без checks() (подделки в старых тестах)
        ведёт себя как раньше: мёржит по своим тестам."""
        return (callable(getattr(self.gh, "checks", None)) and bool(res.head_sha)
                and self._may_auto_merge(res, repo))

    def merge_after_checks(self, tg, task: Task, res: Result, repo: str,
                           approval_id: int | None) -> None:
        """Фоновое ожидание проверок и автомерж (v49). Красное — кнопки человеку."""
        async def run():
            try:
                state, why = await ci_gate.wait(
                    functools.partial(self.gh.checks, res.head_sha, repo),
                    timeout=self.CHECKS_TIMEOUT, grace=self.CHECKS_GRACE,
                    interval=self.CHECKS_INTERVAL)
                merged = None
                if state in (ci_gate.PASS, ci_gate.NONE):
                    merged = await self.try_auto_merge(task, res, repo)
                if merged is not None:
                    await tg.send_message(
                        self.cfg.owner_id,
                        f"🤖 PR #{res.pr_number} влит автомержем. Проверки GitHub: {why}.")
                    if res.site_check:
                        self.announce_site(tg, repo, merged)
                    return
                await asyncio.to_thread(self.store.approve, repo, res.pr_number,
                                        res.head_sha, task.issue_number, res.site_check)
                await asyncio.to_thread(self.store.log, repo, task.issue_number,
                                        "auto-merge-held", f"PR #{res.pr_number}: {why}")
                await tg.send_message(
                    self.cfg.owner_id,
                    f"✋ PR #{res.pr_number} не влит сам. Проверки GitHub: {why}.\n"
                    "Посмотри комментарий ревьюера в PR и реши сам.",
                    reply_markup=pr_buttons(res, approval_id))
            except Exception:  # noqa: BLE001 — сбой ожидания не должен ронять бота
                logger.exception("Автомерж после проверок #%s не удался", res.pr_number)
                try:
                    await asyncio.to_thread(self.store.approve, repo, res.pr_number,
                                            res.head_sha, task.issue_number, res.site_check)
                    await tg.send_message(
                        self.cfg.owner_id,
                        f"⚠️ PR #{res.pr_number}: не смог дождаться проверок, решай сам.",
                        reply_markup=pr_buttons(res, approval_id))
                except Exception:  # noqa: BLE001
                    logger.exception("Не смог сообщить про PR #%s", res.pr_number)
        job = asyncio.create_task(run(), name=f"checks-{repo}-{res.pr_number}")
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    async def try_auto_merge(self, task: Task, res: Result, repo: str) -> str | None:
        """Мёржит сам, если проект помечен автономным. Для репозитория бота — никогда:
        сломанный PR в его собственном коде убьёт систему целиком.

        None — не смёржено, решает человек. Строка — коммит в основной ветке
        (может быть пустой, если GitHub его не вернул).
        """
        if not self._may_auto_merge(res, repo):
            return None
        try:
            merged = await asyncio.to_thread(self.gh.merge_pr, res.pr_number,
                                             res.head_sha, repo)
        except Exception as e:  # noqa: BLE001 — не смогли, значит решает человек
            logger.warning("Автомерж #%s не прошёл: %s", res.pr_number, e)
            return None
        await asyncio.to_thread(self.store.log, repo, task.issue_number, "auto-merged",
                                f"PR #{res.pr_number} {res.head_sha[:7]}")
        return merged or ""

    async def _loop(self, app: Application) -> None:
        """Берёт задачи из базы. Опрос раз в секунду: проще и надёжнее, чем очередь
        в памяти, и переживает перезапуск вместе с состоянием.

        Шаг обёрнут целиком. Раньше защищён был только запуск агента, а падение на
        `claim`, на отметке о жизни или на отправке результата убивало цикл молча:
        бот продолжал отвечать на команды, но задач больше не брал никогда. Снаружи
        это неотличимо от исправного — ровно то, что сторож поймал 7 декабря в 22:51.
        """
        self._last_beat = 0.0
        failures = 0
        while True:
            try:
                await self._tick(app)
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — цикл задач не имеет права умирать
                failures += 1
                logger.exception("Шаг цикла задач не удался")
                if failures == 1:
                    try:
                        await app.bot.send_message(
                            self.cfg.owner_id,
                            "⚠️ Цикл задач споткнулся, продолжаю работать.\n"
                            + explain(e))
                    except Exception:  # noqa: BLE001
                        logger.exception("Не смог сообщить владельцу о сбое цикла")
                # Пауза растёт, иначе сломанный шаг крутится без остановки и заливает лог.
                await asyncio.sleep(min(60.0, self.poll_interval * 2 ** failures))

    async def _beat_loop(self) -> None:
        """Отметка о жизни отдельно от цикла задач (v44).

        Цикл задач может честно ждать: обрыв связи с Telegram, пауза после сбоя.
        Сторож при этом видел молчание и писал «завис». Теперь отметка идёт сама,
        а в ней — когда цикл задач делал шаг; застрявший цикл сторож всё равно
        увидит, только по своему, более долгому порогу.
        """
        while True:
            try:
                await offthread.run(functools.partial(heartbeat.beat, self.cfg.workspace,
                                                      loop_at=self._last_tick),
                                    what="отметка о жизни")
                self._last_beat = time.time()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — отметка не должна умирать от сбоя записи
                logger.warning("Отметка о жизни не записана", exc_info=True)
            await asyncio.sleep(heartbeat.BEAT_EVERY)

    async def _tick(self, app: Application) -> None:
        """Один шаг цикла: отметиться о жизни и, если есть, взять задачу."""
        # Отметка — первым делом, до любых шлюзов. Она значит «цикл задач жив», а
        # не «бот сейчас берёт работу». Когда отметка стояла после потолка
        # расходов и порога брошенных шагов, их честная пауза выглядела для
        # сторожа зависанием: бот здоров, ждёт завтрашнего лимита, а владельцу
        # летит «перестал отмечаться». Ложная тревога хуже молчания — после
        # третьей её перестают читать.
        self._last_tick = time.time()
        if self._beat_task is None and time.time() - self._last_beat >= heartbeat.BEAT_EVERY:
            # Без фоновой отметки (тесты, вызов шага напрямую) — как в v43.
            await offthread.run(functools.partial(heartbeat.beat, self.cfg.workspace,
                                                  loop_at=self._last_tick),
                                what="отметка о жизни")
            self._last_beat = time.time()
        # Брошенный шаг продолжает держать поток, а то и блокировку базы. Один
        # пережить можно, но если их набралось — следующая задача встанет там же,
        # только ещё и с начатой работой. Останавливаемся и говорим вслух.
        if offthread.abandoned() >= STALLED_MAX:
            if not self._stall_warned:
                self._stall_warned = True
                await app.bot.send_message(
                    self.cfg.owner_id,
                    f"⛔ Новые задачи не беру: {offthread.abandoned()} шагов "
                    "зависли и не отпускают поток. Скорее всего рабочая папка "
                    "под синхронизацией или база занята. Перезапусти бота.")
            await asyncio.sleep(self.poll_interval)
            return
        self._stall_warned = False
        # Потолок по деньгам проверяем до того, как брать работу: после агента
        # проверять поздно, деньги уже потрачены.
        if self.cfg.daily_limit_usd:
            today = time.strftime("%Y-%m-%d")
            spent = await offthread.run(self.store.spent, what="счёт за сутки")
            if spent >= self.cfg.daily_limit_usd:
                if self._spend_warned != today:
                    self._spend_warned = today
                    await app.bot.send_message(
                        self.cfg.owner_id,
                        f"💸 Суточный потолок исчерпан: ${spent:.2f} из "
                        f"${self.cfg.daily_limit_usd:.2f}. Задачи не беру до завтра. "
                        "Поднять: DAILY_LIMIT_USD в .env.")
                await asyncio.sleep(self.poll_interval)
                return
        # `claim` помечает задачу взятой и возвращает её одним запросом. Если
        # потолок сорвал нас уже после записи, задача числится в работе, а
        # делать её некому: она не в очереди и не у нас. Возвращаем такие в
        # очередь на следующем шаге — иначе они ждут перезапуска.
        if self._lost_claim:
            self._lost_claim = False
            back = await offthread.run(self.store.requeue_stuck,
                                       what="возврат потерянной задачи")
            if back:
                logger.warning("Вернул в очередь после обрыва: %s",
                               ", ".join(str(i) for _r, i in back))
        # v50: сторож ставит новую версию. Новых задач не берём; когда текущие
        # и фоновые (ожидание проверок, ссылка на сайт) закончились — выходим сами,
        # сторож переключит код и поднимет бота. Убивать нас ему не нужно.
        if updater.update_requested(self.cfg.workspace):
            if not self._update_announced:
                self._update_announced = True
                logger.info("Просят выйти ради обновления: доделываю и выхожу")
            if not self.running and not self._jobs:
                logger.info("Свободен — выхожу ради обновления")
                app.stop_running()
            await asyncio.sleep(self.poll_interval)
            return
        if self.free_worker() is None:
            await asyncio.sleep(self.poll_interval)
            return
        # Память — до взятия задачи: взятая без памяти задача не сделается, а
        # упадёт по таймауту и сожжёт попытку.
        # Неизвестно — тоже не берём (замечание Вовы; раньше пропускали): каждый
        # шаг цикла и есть повторный замер, а у free_mb три источника. После
        # RAM_UNKNOWN_MAX незнаний подряд — одно сообщение владельцу. Сам бот и
        # команды работают: на паузе только приём новых задач.
        if self.cfg.min_free_ram_mb:
            free = ram.free_mb()
            if free is None:
                self._ram_unknown += 1
                if self._ram_unknown >= RAM_UNKNOWN_MAX and not self._ram_unknown_warned:
                    self._ram_unknown_warned = True
                    await app.bot.send_message(
                        self.cfg.owner_id,
                        f"🧠 Не могу узнать свободную память ({self._ram_unknown} замеров "
                        "подряд) — новые задачи не беру, команды работают. Продолжу сам, "
                        "как замер вернётся. Отключить проверку: MIN_FREE_RAM_MB=0.")
                await asyncio.sleep(self.poll_interval)
                return
            self._ram_unknown, self._ram_unknown_warned = 0, False
            if free < self.cfg.min_free_ram_mb:
                if not self._ram_warned:
                    self._ram_warned = True
                    await app.bot.send_message(
                        self.cfg.owner_id,
                        f"🧠 Задачи не беру: свободно {free:.0f} МБ памяти, нужно "
                        f"{self.cfg.min_free_ram_mb}. Закрой лишнее — продолжу сам. "
                        "Порог: MIN_FREE_RAM_MB в .env.")
                await asyncio.sleep(self.poll_interval)
                return
            self._ram_warned = False
        # Остановку прошлого агента подтвердить не вышло: задачу не берём вовсе
        # (взять и вернуть значило бы сжечь попытку). Повторяем снятие сами.
        if any(getattr(w, "cleanup_unknown", False) for w in self.workers):
            if sum(w.clear_orphans() for w in self.workers if getattr(w, "cleanup_unknown", False)):
                if not self._cleanup_warned:
                    self._cleanup_warned = True
                    await app.bot.send_message(self.cfg.owner_id, CLEANUP_UNKNOWN_MESSAGE)
                await asyncio.sleep(self.poll_interval)
                return
        self._cleanup_warned = False
        await self._poll_issues(app)
        # v52: задачи одного проекта — по очереди. Каждая ветвится от main, и если
        # PR предыдущей ещё не влит, следующая строится на пустом месте: на
        # konsept-frisor восемь задач плана ушли восемью PR от голого README,
        # каждая заново собирала каркас, а «финальная проверка» проверяла пустоту.
        if await self._waits_for_previous_pr(app):
            await asyncio.sleep(self.poll_interval)
            return
        try:
            stored = await offthread.run(self.store.claim, what="взятие задачи из базы")
        except offthread.StepStalled:
            self._lost_claim = True
            raise
        if stored is None:
            await asyncio.sleep(self.poll_interval)
            return
        previous = ""
        if stored.attempts:
            previous = await offthread.run(self.store.last_failure,
                                           stored.repo, stored.issue,
                                           what="прошлая ошибка задачи")
        task = Task(stored.issue, stored.title, stored.body,
                    repo=stored.repo, base_branch=stored.base,
                    previous_error=previous)
        worker = self.free_worker()
        if worker is None:  # слот заняли, пока мы ходили в базу за задачей
            logger.warning("Исполнитель занят, #%s пойдёт следующим кругом",
                           task.issue_number)
            await offthread.run(self.store.fail, task.repo, task.issue_number,
                                BUSY_DETAIL, what="возврат задачи в очередь")
            return
        self.running[task.issue_number] = (task, worker)
        # Работу ведём отдельной задачей: иначе цикл стоит на await и вторую
        # задачу не возьмёт никогда, сколько бы исполнителей ни было свободно.
        job = asyncio.create_task(self._work(app, task, worker),
                                  name=f"office-task-{task.issue_number}")
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    def base_of(self, repo: str) -> str:
        """Основная ветка проекта. Незнакомый проект — ветка из .env."""
        return next((r["base_branch"] for r in self.store.projects() if r["repo"] == repo),
                    self.cfg.base_branch)

    # Паузы между попытками отправить сообщение, секунды
    SAY_RETRIES = (2.0, 10.0, 30.0)

    async def _say(self, tg, text: str, retries: tuple[float, ...] = (), **kw) -> bool:
        """Написать владельцу. Исключений не бросает: связь с Telegram — не повод
        терять задачу. False — не доставлено, причина в логе."""
        text = fit_message(text)
        for pause in (*retries, None):
            try:
                await tg.send_message(self.cfg.owner_id, text, **kw)
                return True
            except Exception as e:  # noqa: BLE001
                logger.warning("Сообщение владельцу не отправилось: %s", redact(str(e)))
            if pause is not None:
                await asyncio.sleep(pause)
        logger.error("Сообщение владельцу потеряно: %s", redact(text[:300]))
        return False

    async def _work(self, app: Application, task: Task, worker: Worker) -> None:
        """Одна задача от начала до конца. Исключения наружу не выпускает."""
        try:
            try:
                # Не дошло — работаем дальше: раньше обрыв связи здесь засчитывался
                # задаче как провал, и три обрыва снимали её, ни разу не запустив.
                await self._say(app.bot, f"⚙️ Беру #{task.issue_number}: {task.title}")
                res = await worker.handle(task)
            except Exception as e:  # noqa: BLE001 — одна задача не валит остальные
                logger.exception("Задача #%s не доехала", task.issue_number)
                await offthread.run(self.store.fail, task.repo, task.issue_number,
                                    str(e)[:500], what="запись провала задачи")
                return
            if res.cost_usd:
                await offthread.run(self.store.add_spend, res.cost_usd, what="учёт расходов")
                await offthread.run(self.store.record_cost, task.repo, task.issue_number,
                                    res.cost_usd, what="цена попытки")
            if res.peak_mb:
                await offthread.run(self.store.record_peak, task.repo, task.issue_number, res.peak_mb,
                                    what="запись пика памяти")
            text = format_result(task, res)
            # Второй взгляд — после PR и до кнопки: смотреть уже есть на что, а
            # исправить по дороге нельзя, и значит это именно взгляд со стороны.
            if res.ok and res.pr_number and self.cfg.review_pr:
                try:
                    look = await worker.review(task)
                except Exception:  # noqa: BLE001 — мнение со стороны необязательно
                    # Раньше сбой здесь уносил всё: PR открыт, а задача навсегда
                    # «в работе», без сообщения и без кнопки.
                    logger.exception("Ревью #%s не состоялось", task.issue_number)
                    look = None
                if look is not None:
                    await offthread.run(self.store.log, task.repo, task.issue_number,
                                        "review", f"замечаний: {len(look.notes)}",
                                        what="запись ревью")
                    text += "\n\n" + reviewer.as_message(look)
            if res.ok:
                await offthread.run(self.store.finish, task.repo, task.issue_number,
                                    res.pr_url or "", what="запись результата")
            elif res.cancelled:
                await offthread.run(self.store.cancel, task.repo, task.issue_number,
                                    what="отмена задачи")
            elif getattr(res, "nothing_to_do", False):
                await offthread.run(self.store.finish, task.repo, task.issue_number,
                                    "без изменений", what="запись итога без правок")
            else:
                detail = res.error or ""
                if res.tests_passed is False and res.tests_output:
                    detail = (detail + "\n" + res.tests_output).strip()
                n = await offthread.run(self.store.fail, task.repo, task.issue_number,
                                        detail[:1500], what="запись провала задачи")
                if n >= self.store.limit:
                    text += (f"\n\n⛔ Попытка {n} из {self.store.limit}. "
                             "Больше сам браться не буду — почини причину "
                             "или закрой issue.")
                else:
                    text += (f"\n\nПопытка {n} из {self.store.limit}. Вернусь к ней "
                             f"через {int(self.store.RETRY_AFTER // 60)} мин.")
            buttons, extra = await self.settle(task, res, app.bot)
            text += extra
            await self._say(app.bot, text, self.SAY_RETRIES, reply_markup=buttons,
                            disable_web_page_preview=True)
            await self.send_shots(app.bot, res)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — одна задача не валит бота
            logger.exception("Задача #%s не доехала до конца", task.issue_number)
        finally:
            self.running.pop(task.issue_number, None)
