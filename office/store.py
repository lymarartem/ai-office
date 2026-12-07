"""Долговременное состояние AI Office: очередь задач, попытки, одобренные PR.

Зачем не в памяти: при перезапуске бот терял очередь, счётчик попыток и список PR,
для которых кнопка Merge уже заработала. После падения посреди задачи она повисала
в воздухе. Здесь всё это переживает рестарт, а повторная постановка той же задачи
не плодит дубли.

Таблицы:
  tasks     — задача на issue, одна строка на номер issue
  approvals — PR, прошедший проверки, вместе с хэшем проверенного коммита
  events    — журнал: что и когда происходило с задачей
"""
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

QUEUED, RUNNING, DONE, FAILED, CANCELLED, EXHAUSTED = (
    "queued", "running", "done", "failed", "cancelled", "exhausted")
ACTIVE = (QUEUED, RUNNING)
MAX_ATTEMPTS = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    issue      INTEGER PRIMARY KEY,
    title      TEXT NOT NULL,
    body       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    repo       TEXT NOT NULL DEFAULT '',
    base       TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, created_at);
CREATE TABLE IF NOT EXISTS approvals (
    pr         INTEGER PRIMARY KEY,
    sha        TEXT NOT NULL,
    issue      INTEGER,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    repo        TEXT PRIMARY KEY,
    base_branch TEXT NOT NULL DEFAULT 'main',
    autonomous  INTEGER NOT NULL DEFAULT 0,
    active      INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    issue  INTEGER NOT NULL,
    at     REAL NOT NULL,
    kind   TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_issue ON events(issue, id);
"""


def _locked(fn):
    """Все обращения к базе идут через один замок: соединение общее для потоков."""
    def wrapper(self, *a, **kw):
        with self._lock:
            return fn(self, *a, **kw)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


@dataclass(frozen=True)
class StoredTask:
    issue: int
    title: str
    body: str
    status: str
    attempts: int
    repo: str = ""
    base: str = ""


class Store:
    def __init__(self, path: Path, limit: int = MAX_ATTEMPTS):
        self.path = Path(path)
        self.limit = limit
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # бот ходит сюда из рабочих потоков asyncio.to_thread, поэтому соединение
        # общее, а доступ к нему сериализован замком
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), isolation_level=None,
                                  check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        if sqlite3.sqlite_version_info < (3, 35):  # нужен UPDATE ... RETURNING
            raise RuntimeError(
                f"Нужен SQLite 3.35+, а здесь {sqlite3.sqlite_version}. "
                "Обнови Python — в 3.11 и новее нужная версия уже есть.")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Старая база без колонок проекта не должна мешать обновлению."""
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(tasks)")}
        for column in ("repo", "base"):
            if column not in have:
                self.db.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")

    @_locked
    def close(self) -> None:
        self.db.close()

    # --- журнал ---

    @_locked
    def log(self, issue: int, kind: str, detail: str = "") -> None:
        self.db.execute("INSERT INTO events (issue, at, kind, detail) VALUES (?,?,?,?)",
                        (issue, time.time(), kind, detail[:2000]))

    @_locked
    def last_failure(self, issue: int) -> str:
        """Чем кончилась прошлая попытка. Без этого агент повторяет свою же ошибку."""
        row = self.db.execute(
            "SELECT detail FROM events WHERE issue=? AND kind IN ('failed','exhausted')"
            " ORDER BY id DESC LIMIT 1", (issue,)).fetchone()
        return (row["detail"] or "") if row else ""

    @_locked
    def recent_events(self, limit: int = 15) -> list[sqlite3.Row]:
        """Последнее, что происходило в системе, независимо от задачи."""
        return list(self.db.execute(
            "SELECT issue, kind, detail, at FROM events ORDER BY id DESC LIMIT ?", (limit,)))

    @_locked
    def counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, COUNT(*) n FROM tasks GROUP BY status")
        return {r["status"]: r["n"] for r in rows}

    @_locked
    def history(self, issue: int, limit: int = 20) -> list[sqlite3.Row]:
        return list(self.db.execute(
            "SELECT kind, detail, at FROM events WHERE issue=? ORDER BY id DESC LIMIT ?",
            (issue, limit)))

    # --- очередь ---

    @_locked
    def add(self, issue: int, title: str, body: str = "", repo: str = "",
            base: str = "") -> bool:
        """Ставит задачу в очередь. False, если она уже есть и ещё не доделана."""
        row = self.db.execute("SELECT status FROM tasks WHERE issue=?", (issue,)).fetchone()
        now = time.time()
        if row is not None:
            if row["status"] in ACTIVE:
                return False  # дубль: та же задача уже в работе или ждёт
            self.db.execute(
                "UPDATE tasks SET title=?, body=?, status=?, repo=?, base=?, updated_at=?"
                " WHERE issue=?", (title, body, QUEUED, repo, base, now, issue))
        else:
            self.db.execute(
                "INSERT INTO tasks (issue, title, body, status, attempts, repo, base,"
                " created_at, updated_at) VALUES (?,?,?,?,0,?,?,?,?)",
                (issue, title, body, QUEUED, repo, base, now, now))
        self.log(issue, "queued")
        return True

    @_locked
    def claim(self) -> StoredTask | None:
        """Берёт самую старую задачу из очереди и помечает её выполняющейся.

        Одним UPDATE, а не чтением с последующей записью: иначе два потока успевают
        прочитать одну и ту же строку и взять задачу дважды.
        """
        row = self.db.execute(
            "UPDATE tasks SET status=?, updated_at=? WHERE issue = ("
            "  SELECT issue FROM tasks WHERE status=? ORDER BY created_at, issue LIMIT 1"
            ") RETURNING issue, title, body, attempts, repo, base",
            (RUNNING, time.time(), QUEUED)).fetchone()
        if row is None:
            return None
        self.log(row["issue"], "claimed", f"попытка {row['attempts'] + 1}")
        return StoredTask(row["issue"], row["title"], row["body"], RUNNING, row["attempts"],
                          row["repo"], row["base"])

    @_locked
    def finish(self, issue: int, detail: str = "") -> None:
        self._set(issue, DONE, detail)

    @_locked
    def cancel(self, issue: int, detail: str = "") -> None:
        self._set(issue, CANCELLED, detail)

    @_locked
    def fail(self, issue: int, detail: str = "") -> int:
        """Отмечает неудачу и возвращает номер попытки. Исчерпав лимит, задача выбывает."""
        row = self.db.execute("SELECT attempts FROM tasks WHERE issue=?", (issue,)).fetchone()
        attempts = (row["attempts"] if row else 0) + 1
        status = EXHAUSTED if attempts >= self.limit else FAILED
        self.db.execute("UPDATE tasks SET status=?, attempts=?, updated_at=? WHERE issue=?",
                        (status, attempts, time.time(), issue))
        self.log(issue, status, detail)
        return attempts

    def _set(self, issue: int, status: str, detail: str = "") -> None:
        self.db.execute("UPDATE tasks SET status=?, updated_at=? WHERE issue=?",
                        (status, time.time(), issue))
        self.log(issue, status, detail)

    @_locked
    def requeue_stuck(self) -> list[int]:
        """После падения посреди работы задача остаётся running. Возвращаем её в очередь,
        но попытку засчитываем: иначе бот будет падать на ней бесконечно."""
        rows = list(self.db.execute("SELECT issue, attempts FROM tasks WHERE status=?", (RUNNING,)))
        back = []
        for r in rows:
            attempts = r["attempts"] + 1
            status = EXHAUSTED if attempts >= self.limit else QUEUED
            self.db.execute("UPDATE tasks SET status=?, attempts=?, updated_at=? WHERE issue=?",
                            (status, attempts, time.time(), r["issue"]))
            self.log(r["issue"], "interrupted", f"попытка {attempts}")
            if status == QUEUED:
                back.append(r["issue"])
        return back

    @_locked
    def pending(self) -> int:
        row = self.db.execute("SELECT COUNT(*) n FROM tasks WHERE status=?", (QUEUED,)).fetchone()
        return row["n"]

    @_locked
    def known(self, issue: int) -> bool:
        return self.db.execute("SELECT 1 FROM tasks WHERE issue=?", (issue,)).fetchone() is not None

    @_locked
    def attempts(self, issue: int) -> int:
        row = self.db.execute("SELECT attempts FROM tasks WHERE issue=?", (issue,)).fetchone()
        return row["attempts"] if row else 0

    @_locked
    def exhausted(self, issue: int) -> bool:
        return self.attempts(issue) >= self.limit

    # --- проекты: над каким репозиторием работает агент ---

    @_locked
    def add_project(self, repo: str, base_branch: str = "main",
                    autonomous: bool = False) -> None:
        self.db.execute(
            "INSERT INTO projects (repo, base_branch, autonomous, active, created_at)"
            " VALUES (?,?,?,0,?) ON CONFLICT(repo) DO UPDATE SET base_branch=excluded.base_branch",
            (repo, base_branch, int(autonomous), time.time()))

    @_locked
    def set_active(self, repo: str) -> None:
        self.db.execute("UPDATE projects SET active=0")
        self.db.execute("UPDATE projects SET active=1 WHERE repo=?", (repo,))

    @_locked
    def active_project(self) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM projects WHERE active=1").fetchone()

    @_locked
    def projects(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM projects ORDER BY created_at"))

    @_locked
    def set_autonomous(self, repo: str, value: bool) -> None:
        self.db.execute("UPDATE projects SET autonomous=? WHERE repo=?", (int(value), repo))

    # --- одобренные PR: кнопка Merge переживает перезапуск ---

    @_locked
    def approve(self, pr: int, sha: str, issue: int | None = None) -> None:
        self.db.execute(
            "INSERT INTO approvals (pr, sha, issue, created_at) VALUES (?,?,?,?)"
            " ON CONFLICT(pr) DO UPDATE SET sha=excluded.sha, created_at=excluded.created_at",
            (pr, sha, issue, time.time()))

    @_locked
    def approved_sha(self, pr: int) -> str | None:
        row = self.db.execute("SELECT sha FROM approvals WHERE pr=?", (pr,)).fetchone()
        return row["sha"] if row else None

    @_locked
    def drop_approval(self, pr: int) -> None:
        self.db.execute("DELETE FROM approvals WHERE pr=?", (pr,))
