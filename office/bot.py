"""Telegram-пульт AI Office 2.0. Отвечает только владельцу."""
import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, filters)

from office.config import Settings
from office.github import GitHub, GitHubError
from office.worker import Result, Task, Worker

logger = logging.getLogger(__name__)

HELP = (
    "AI Office 2.0\n\n"
    "/task <что сделать> — создать задачу для агента\n"
    "   первая строка = заголовок, остальное = описание\n"
    "/queue — что в очереди\n"
    "/ping — проверить, что бот жив\n"
    "/help — эта справка"
)


def parse_task_text(text: str) -> tuple[str, str]:
    """'/task Заголовок\\nописание' → ('Заголовок', 'описание')."""
    parts = text.split(maxsplit=1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    title, _, body = rest.partition("\n")
    return title.strip()[:120], body.strip()


def format_result(task: Task, res: Result) -> str:
    if not res.ok:
        return f"❌ Задача #{task.issue_number} не выполнена\n\n{res.error[:1500]}"
    tests = {True: "✅ тесты прошли",
             False: "❌ тесты упали — Merge заблокирован, смотри PR",
             None: "⚪ тестов нет — Merge заблокирован, проверь руками"}[res.tests_passed]
    if res.gate_touched:
        shown = "\n".join(f"  • {x}" for x in res.gate_touched[:6])
        tests += ("\n🔒 Merge заблокирован: агент тронул проверки или окружение:\n"
                  f"{shown}\nПосмотри diff на GitHub и смёржи там, если всё честно.")
    warn = "".join(f"\n⚠️ {w}" for w in res.warnings)
    sha = f"\nкоммит {res.head_sha[:7]}" if res.head_sha else ""
    return (f"✅ Задача #{task.issue_number} готова\n{task.title}\n\n"
            f"{res.summary[:1200]}\n\n{tests}{warn}{sha}\nPR: {res.pr_url}")


def pr_buttons(res: Result) -> InlineKeyboardMarkup | None:
    """Merge показываем только если мёржить безопасно (res.mergeable). Закрыть можно всегда."""
    if not (res.ok and res.pr_number):
        return None
    row = []
    if res.mergeable:
        row.append(InlineKeyboardButton("✅ Merge", callback_data=f"merge:{res.pr_number}"))
    row.append(InlineKeyboardButton("✖️ Закрыть", callback_data=f"close:{res.pr_number}"))
    return InlineKeyboardMarkup([row])


class OfficeBot:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.gh = GitHub(cfg.github_token, cfg.github_repo)
        self.worker = Worker(cfg, self.gh)
        self.queue: asyncio.Queue[Task] = asyncio.Queue()
        self.current: Task | None = None
        self.queued: set[int] = set()
        # PR → sha проверенного коммита. Мёржить можно только такие PR и только этот коммит
        self.green_prs: dict[int, str] = {}
        self.owner = filters.User(user_id=cfg.owner_id)

    def build(self) -> Application:
        app = Application.builder().token(self.cfg.telegram_token).post_init(self._start).build()
        app.add_handler(CommandHandler(["start", "help"], self.cmd_help, filters=self.owner))
        app.add_handler(CommandHandler("task", self.cmd_task, filters=self.owner))
        app.add_handler(CommandHandler("queue", self.cmd_queue, filters=self.owner))
        app.add_handler(CommandHandler("ping", self.cmd_ping, filters=self.owner))
        app.add_handler(CallbackQueryHandler(self.on_button, pattern=r"^(merge|close):\d+$"))
        return app

    async def enqueue(self, task: Task) -> bool:
        if task.issue_number in self.queued:
            return False
        self.queued.add(task.issue_number)
        await self.queue.put(task)
        return True

    async def recover(self) -> list[int]:
        """После перезапуска подхватить открытые задачи агента, у которых ещё нет PR."""
        restored = []
        issues = await asyncio.to_thread(self.gh.open_agent_issues)
        for i in issues:
            task = Task(i["number"], i["title"], i["body"])
            if await asyncio.to_thread(self.gh.has_open_pr, task.branch):
                continue
            if await self.enqueue(task):
                restored.append(task.issue_number)
        return restored

    async def _start(self, app: Application) -> None:
        notes = []
        if self.cfg.sandbox != "docker":
            notes.append("⚠️ Песочница выключена: агент и тесты работают прямо на компьютере. "
                         "Включи AGENT_SANDBOX=docker, когда поставишь Docker.")
        try:
            restored = await self.recover()
            if restored:
                notes.append("♻️ Вернул в очередь: " + ", ".join(f"#{n}" for n in restored))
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
        app.create_task(self._loop(app))

    async def cmd_help(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(HELP)

    async def cmd_task(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        title, body = parse_task_text(update.message.text or "")
        if not title:
            await update.message.reply_text("Напиши задачу: /task Добавить кнопку «Назад»")
            return
        issue = await asyncio.to_thread(self.gh.create_issue, title, body)
        await self.enqueue(Task(issue["number"], title, body))
        await update.message.reply_text(
            f"📝 Issue #{issue['number']} создан, в очереди: {self.queue.qsize()}\n{issue['url']}")

    async def cmd_queue(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        now = f"#{self.current.issue_number} {self.current.title}" if self.current else "ничего"
        await update.message.reply_text(f"Сейчас: {now}\nВ очереди: {self.queue.qsize()}")

    async def cmd_ping(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("pong")

    async def on_button(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if q.from_user.id != self.cfg.owner_id:
            await q.answer("Нет доступа", show_alert=True)
            return
        action, num = q.data.split(":")
        pr = int(num)
        sha = self.green_prs.get(pr)
        if action == "merge" and not sha:
            await q.answer("Merge только для PR с зелёными тестами. Проверь и смёржи на GitHub.",
                           show_alert=True)
            return
        try:
            if action == "merge":
                await asyncio.to_thread(self.gh.merge_pr, pr, sha)
                note = f"🟢 PR #{num} смёржен (коммит {sha[:7]})"
            else:
                await asyncio.to_thread(self.gh.close_pr, pr)
                note = f"⚫ PR #{num} закрыт"
            self.green_prs.pop(pr, None)
        except GitHubError as e:
            if action == "merge" and e.status == 409:
                self.green_prs.pop(pr, None)  # проверенный коммит устарел: кнопка больше не годится
                note = (f"⚠️ PR #{num} изменился после проверки, Merge отменён. "
                        "Открой PR и проверь новый код.")
            else:
                note = f"⚠️ Не вышло: {e}"
        except Exception as e:  # noqa: BLE001
            note = f"⚠️ Не вышло: {e}"
        await q.answer()
        await q.edit_message_reply_markup(None)
        await q.message.reply_text(note)

    async def _loop(self, app: Application) -> None:
        while True:
            task = await self.queue.get()
            self.current = task
            await app.bot.send_message(self.cfg.owner_id,
                                       f"⚙️ Беру #{task.issue_number}: {task.title}")
            res = await self.worker.handle(task)
            self.current = None
            self.queued.discard(task.issue_number)
            buttons = pr_buttons(res)
            if res.mergeable:
                self.green_prs[res.pr_number] = res.head_sha
            await app.bot.send_message(self.cfg.owner_id, format_result(task, res),
                                       reply_markup=buttons, disable_web_page_preview=True)
            self.queue.task_done()
