"""Telegram-пульт AI Office 2.0. Отвечает только владельцу."""
import asyncio
import logging
import os
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, filters)

from office.config import Settings
from office.github import GitHub, GitHubError
from office.store import Store
from office.worker import Result, Task, Worker

logger = logging.getLogger(__name__)

HELP = (
    "AI Office 2.0\n\n"
    "/task <что сделать> — создать задачу для агента\n"
    "   первая строка = заголовок, остальное = описание\n"
    "/ping — проверить, что бот жив\n"
    "/status — что происходит прямо сейчас\n"
    "/cancel — отменить текущую задачу\n"
    "/queue — что в очереди\n"
    "/projects — список проектов\n"
    "/project owner/repo [ветка] — переключиться или добавить\n"
    "/auto on|off — мёржить зелёные PR без меня (не для самого бота)\n"
    "/log [номер] — что происходило\n"
    "/health — состояние системы\n"
    "/help — эта справка"
)


# Имя репозитория становится именем папки, поэтому «..» и прочие сюрпризы отсекаем сразу.
REPO_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def valid_repo(name: str) -> bool:
    parts = name.split("/")
    return (len(parts) == 2 and all(parts)
            and all(REPO_PART.fullmatch(p) and p not in (".", "..") for p in parts))


def folder_size_mb(path) -> int:
    """Клоны проектов копятся и места не освобождают — пусть это видно."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total // 1024 // 1024


def human_time(seconds: int) -> str:
    m, s = divmod(max(seconds, 0), 60)
    return f"{m} мин {s} с" if m else f"{s} с"


def parse_task_text(text: str) -> tuple[str, str]:
    """'/task Заголовок\\nописание' → ('Заголовок', 'описание')."""
    parts = text.split(maxsplit=1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    title, _, body = rest.partition("\n")
    return title.strip()[:120], body.strip()


def tail_lines(text: str, count: int, width: int = 1200) -> str:
    """Последние строки вывода: без них владелец не видит, почему тесты не прошли."""
    lines = [ln.rstrip() for ln in text.strip().splitlines() if ln.strip()]
    return "\n".join(lines[-count:])[-width:]


def format_result(task: Task, res: Result) -> str:
    if getattr(res, "cancelled", False):
        return f"🛑 Задача #{task.issue_number} отменена\n{task.title}"
    if not res.ok:
        return f"❌ Задача #{task.issue_number} не выполнена\n\n{res.error[:1500]}"
    tests = {True: "✅ тесты прошли",
             False: "❌ тесты упали — Merge заблокирован, смотри PR",
             None: "⚪ тесты не прогонялись — Merge заблокирован, проверь руками"}[res.tests_passed]
    if res.tests_passed is not True and res.tests_output:
        tests += "\n\n" + tail_lines(res.tests_output, 12)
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
        # Состояние живёт в SQLite: очередь, попытки и одобренные PR переживают перезапуск
        self.store = Store(cfg.workspace / "office.db")
        self.current: Task | None = None
        self.exhausted: list[int] = []  # задачи, исчерпавшие лимит попыток
        self.poll_interval = 1.0
        self.started = time.monotonic()
        self.owner = filters.User(user_id=cfg.owner_id)

    def build(self) -> Application:
        app = Application.builder().token(self.cfg.telegram_token).post_init(self._start).build()
        app.add_handler(CommandHandler(["start", "help"], self.cmd_help, filters=self.owner))
        app.add_handler(CommandHandler("task", self.cmd_task, filters=self.owner))
        app.add_handler(CommandHandler("queue", self.cmd_queue, filters=self.owner))
        app.add_handler(CommandHandler("ping", self.cmd_ping, filters=self.owner))
        app.add_handler(CommandHandler("status", self.cmd_status, filters=self.owner))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel, filters=self.owner))
        app.add_handler(CommandHandler("projects", self.cmd_projects, filters=self.owner))
        app.add_handler(CommandHandler("project", self.cmd_project, filters=self.owner))
        app.add_handler(CommandHandler("auto", self.cmd_auto, filters=self.owner))
        app.add_handler(CommandHandler("log", self.cmd_log, filters=self.owner))
        app.add_handler(CommandHandler("health", self.cmd_health, filters=self.owner))
        app.add_handler(CallbackQueryHandler(self.on_button, pattern=r"^(merge|close):\d+$"))
        return app

    async def enqueue(self, task: Task) -> bool:
        """False, если такая задача уже стоит в очереди или выполняется."""
        return await asyncio.to_thread(
            self.store.add, task.issue_number, task.title, task.body,
            task.repo, task.base_branch)

    async def recover(self) -> list[int]:
        """Вернуть в работу то, что прервалось. Сначала своя база, потом GitHub."""
        self.exhausted = []
        restored = list(await asyncio.to_thread(self.store.requeue_stuck))
        issues = await asyncio.to_thread(self.gh.open_agent_issues)
        for i in issues:
            task = Task(i["number"], i["title"], i["body"])
            if self.store.known(task.issue_number):
                if self.store.exhausted(task.issue_number):
                    self.exhausted.append(task.issue_number)
                continue  # про эту задачу база знает, её судьбу решает она
            if await asyncio.to_thread(self.gh.has_open_pr, task.branch):
                continue
            if await self.enqueue(task):
                restored.append(task.issue_number)
        return sorted(set(restored))

    async def _start(self, app: Application) -> None:
        notes = []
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
        app.create_task(self._loop(app))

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
        await asyncio.to_thread(self.store.add_project, repo, base)
        await asyncio.to_thread(self.store.set_active, repo)
        await update.message.reply_text(f"✅ Работаю над {repo}, ветка {base}")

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
            rows = await asyncio.to_thread(self.store.history, issue)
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

    async def cmd_health(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        counts = await asyncio.to_thread(self.store.counts)
        repo, base, auto = self.current_project()
        lines = [
            f"Проект: {repo} ({base}){' · авто' if auto else ''}",
            f"Модель: {self.cfg.agent_model or 'по умолчанию'} · "
            f"песочница: {self.cfg.sandbox}",
            f"Аптайм: {human_time(int(time.monotonic() - self.started))}",
            f"Задачи: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "ни одной"),
            f"Рабочая папка: {folder_size_mb(self.cfg.workspace)} МБ",
        ]
        if self.current:
            lines.append(f"Сейчас: #{self.current.issue_number} · {self.worker.step or 'работаю'}")
        await update.message.reply_text("\n".join(lines))

    async def cmd_status(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.current:
            await update.message.reply_text(
                f"Сейчас ничего не делаю.\nВ очереди: {self.store.pending()}")
            return
        task = self.current
        tries = self.store.attempts(task.issue_number)
        step = self.worker.step or "работаю"
        limit = human_time(self.cfg.agent_timeout)
        lines = [f"⚙️ #{task.issue_number}: {task.title}",
                 f"Этап: {step}",
                 f"Идёт: {human_time(self.worker.elapsed())} (предел {limit})",
                 f"В очереди ещё: {self.store.pending()}"]
        if tries:
            lines.append(f"Попытка: {tries + 1} из {self.store.limit}")
        lines.append("Отменить: /cancel")
        await update.message.reply_text("\n".join(lines))

    async def cmd_cancel(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.current:
            await update.message.reply_text("Сейчас нечего отменять.")
            return
        number = self.current.issue_number
        if self.worker.cancel():
            await update.message.reply_text(f"🛑 Останавливаю #{number}…")
        else:
            await update.message.reply_text(
                f"#{number} сейчас между шагами, остановлю на следующем.")

    async def on_button(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if q.from_user.id != self.cfg.owner_id:
            await q.answer("Нет доступа", show_alert=True)
            return
        action, num = q.data.split(":")
        pr = int(num)
        sha = self.store.approved_sha(pr)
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
            self.store.drop_approval(pr)
        except GitHubError as e:
            if action == "merge" and e.status == 409:
                self.store.drop_approval(pr)  # проверенный коммит устарел: кнопка больше не годится
                note = (f"⚠️ PR #{num} изменился после проверки, Merge отменён. "
                        "Открой PR и проверь новый код.")
            else:
                note = f"⚠️ Не вышло: {e}"
        except Exception as e:  # noqa: BLE001
            note = f"⚠️ Не вышло: {e}"
        await q.answer()
        await q.edit_message_reply_markup(None)
        await q.message.reply_text(note)

    async def try_auto_merge(self, task: Task, res: Result, repo: str) -> bool:
        """Мёржит сам, если проект помечен автономным. Для репозитория бота — никогда:
        сломанный PR в его собственном коде убьёт систему целиком."""
        row = self.store.active_project()
        autonomous = bool(row and row["repo"] == repo and row["autonomous"])
        if not autonomous or self.self_repo(repo):
            return False
        try:
            await asyncio.to_thread(self.gh.merge_pr, res.pr_number, res.head_sha, repo)
        except Exception as e:  # noqa: BLE001 — не смогли, значит решает человек
            logger.warning("Автомерж #%s не прошёл: %s", res.pr_number, e)
            return False
        await asyncio.to_thread(self.store.log, task.issue_number, "auto-merged",
                                f"PR #{res.pr_number} {res.head_sha[:7]}")
        return True

    async def _loop(self, app: Application) -> None:
        """Берёт задачи из базы. Опрос раз в секунду: проще и надёжнее, чем очередь
        в памяти, и переживает перезапуск вместе с состоянием."""
        while True:
            stored = await asyncio.to_thread(self.store.claim)
            if stored is None:
                await asyncio.sleep(self.poll_interval)
                continue
            previous = ""
            if stored.attempts:
                previous = await asyncio.to_thread(self.store.last_failure, stored.issue)
            task = Task(stored.issue, stored.title, stored.body,
                        repo=stored.repo, base_branch=stored.base,
                        previous_error=previous)
            self.current = task
            try:
                await app.bot.send_message(self.cfg.owner_id,
                                           f"⚙️ Беру #{task.issue_number}: {task.title}")
                res = await self.worker.handle(task)
            except Exception as e:  # noqa: BLE001 — цикл не должен умирать из-за одной задачи
                logger.exception("Цикл упал на #%s", task.issue_number)
                await asyncio.to_thread(self.store.fail, task.issue_number, str(e)[:500])
                self.current = None
                continue
            self.current = None
            text = format_result(task, res)
            if res.ok:
                await asyncio.to_thread(self.store.finish, task.issue_number,
                                        res.pr_url or "")
            elif res.cancelled:
                await asyncio.to_thread(self.store.cancel, task.issue_number)
            else:
                detail = res.error or ""
                if res.tests_passed is False and res.tests_output:
                    detail = (detail + "\n" + res.tests_output).strip()
                n = await asyncio.to_thread(self.store.fail, task.issue_number, detail[:1500])
                if n >= self.store.limit:
                    text += (f"\n\n⛔ Попытка {n} из {self.store.limit}. "
                             "Больше сам браться не буду — почини причину "
                             "или закрой issue.")
                else:
                    text += f"\n\nПопытка {n} из {self.store.limit}, вернусь к ней позже."
            buttons = pr_buttons(res)
            if res.mergeable:
                repo = task.repo or self.cfg.github_repo
                if await self.try_auto_merge(task, res, repo):
                    text += "\n\n🤖 Автомерж: PR влит без твоего участия."
                    buttons = None
                else:
                    await asyncio.to_thread(self.store.approve, res.pr_number, res.head_sha,
                                            task.issue_number)
            await app.bot.send_message(self.cfg.owner_id, text,
                                       reply_markup=buttons,
                                       disable_web_page_preview=True)
