"""Telegram-пульт AI Office 2.0. Отвечает только владельцу."""
import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, filters)

from office.config import Settings
from office.github import GitHub
from office.worker import Result, Task, Worker

logger = logging.getLogger(__name__)

HELP = (
    "AI Office 2.0\n\n"
    "/task <что сделать> — создать задачу для агента\n"
    "   первая строка = заголовок, остальное = описание\n"
    "/queue — что в очереди\n"
    "/ping — проверка, что бот жив (ответ: pong)\n"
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
    tests = {True: "✅ тесты прошли", False: "❌ тесты упали — смотри PR",
             None: "⚪ тестов нет"}[res.tests_passed]
    return (f"✅ Задача #{task.issue_number} готова\n{task.title}\n\n"
            f"{res.summary[:1200]}\n\n{tests}\nPR: {res.pr_url}")


class OfficeBot:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.gh = GitHub(cfg.github_token, cfg.github_repo)
        self.worker = Worker(cfg, self.gh)
        self.queue: asyncio.Queue[Task] = asyncio.Queue()
        self.current: Task | None = None
        self.owner = filters.User(user_id=cfg.owner_id)

    def build(self) -> Application:
        app = Application.builder().token(self.cfg.telegram_token).post_init(self._start).build()
        app.add_handler(CommandHandler(["start", "help"], self.cmd_help, filters=self.owner))
        app.add_handler(CommandHandler("task", self.cmd_task, filters=self.owner))
        app.add_handler(CommandHandler("queue", self.cmd_queue, filters=self.owner))
        app.add_handler(CallbackQueryHandler(self.on_button, pattern=r"^(merge|close):\d+$"))
        # отдельная группа: /ping не пересекается с остальными командами,
        # а состав основной группы (group 0) остаётся прежним
        app.add_handler(CommandHandler("ping", self.cmd_ping, filters=self.owner), group=1)
        return app

    async def _start(self, app: Application) -> None:
        app.create_task(self._loop(app))

    async def cmd_help(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(HELP)

    async def cmd_ping(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("pong")

    async def cmd_task(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        title, body = parse_task_text(update.message.text or "")
        if not title:
            await update.message.reply_text("Напиши задачу: /task Добавить кнопку «Назад»")
            return
        issue = await asyncio.to_thread(self.gh.create_issue, title, body)
        await self.queue.put(Task(issue["number"], title, body))
        await update.message.reply_text(
            f"📝 Issue #{issue['number']} создан, в очереди: {self.queue.qsize()}\n{issue['url']}")

    async def cmd_queue(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        now = f"#{self.current.issue_number} {self.current.title}" if self.current else "ничего"
        await update.message.reply_text(f"Сейчас: {now}\nВ очереди: {self.queue.qsize()}")

    async def on_button(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if q.from_user.id != self.cfg.owner_id:
            await q.answer("Нет доступа", show_alert=True)
            return
        action, num = q.data.split(":")
        try:
            if action == "merge":
                await asyncio.to_thread(self.gh.merge_pr, int(num))
                note = f"🟢 PR #{num} смёржен"
            else:
                await asyncio.to_thread(self.gh.close_pr, int(num))
                note = f"⚫ PR #{num} закрыт"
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
            buttons = None
            if res.ok and res.pr_number:
                buttons = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Merge", callback_data=f"merge:{res.pr_number}"),
                    InlineKeyboardButton("✖️ Закрыть", callback_data=f"close:{res.pr_number}"),
                ]])
            await app.bot.send_message(self.cfg.owner_id, format_result(task, res),
                                       reply_markup=buttons, disable_web_page_preview=True)
            self.queue.task_done()
