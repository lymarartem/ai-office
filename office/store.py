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
-- Ключ задачи — пара (репозиторий, номер). Номера issue у каждого проекта свои:
-- с ключом по одному номеру задача #1 второго проекта молча затирала первую.
CREATE TABLE IF NOT EXISTS tasks (
    repo       TEXT NOT NULL DEFAULT '',
    issue      INTEGER NOT NULL,
    title      TEXT NOT NULL,
    body       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    base       TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo, issue)
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, created_at);
-- То же про PR. Плюс свой короткий id: кнопки Telegram носят в callback_data
-- именно его, а не номер PR, иначе кнопка не знает, какой из одинаковых PR её.
CREATE TABLE IF NOT EXISTS approvals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    repo       TEXT NOT NULL DEFAULT '',
    pr         INTEGER NOT NULL,
    sha        TEXT NOT NULL,
    issue      INTEGER,
    created_at REAL NOT NULL,
    UNIQUE (repo, pr)
);
CREATE TABLE IF NOT EXISTS plans (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    repo       TEXT NOT NULL,
    request    TEXT NOT NULL,
    -- предложенные задачи одним JSON: до кнопки владельца это ещё не задачи,
    -- и заводить им строки в tasks рано
    proposals  TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    repo        TEXT PRIMARY KEY,
    base_branch TEXT NOT NULL DEFAULT 'main',
    autonomous  INTEGER NOT NULL DEFAULT 0,
    active      INTEGER NOT NULL DEFAULT 0,
    -- чем проверять этот проект; пусто — определяем по репозиторию сами
    test_cmd    TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS spend (
    day  TEXT PRIMARY KEY,
    usd  REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    repo   TEXT NOT NULL DEFAULT '',
    issue  INTEGER NOT NULL,
    at     REAL NOT NULL,
    kind   TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_issue ON events(issue, id);
"""


# Событие «задачу взяли в работу». Отдельное имя, а не статус: статус ходит
# туда-обратно, а событий ровно столько, сколько было попыток. Статистика
# считает попытки по ним, и когда здесь стояла строка-литерал в одном месте и
# другая константа в другом, она молча показывала ноль.
CLAIMED = "claimed"

# События исхода. По ним, а не по статусу задачи, считаются метрики: статус
# done значит «агент открыл PR», а влит он или нет, знает только Merge.
PR_OPEN = "pr-open"        # PR открыт, решение за владельцем
PR_BLOCKED = "pr-blocked"  # PR открыт, но Merge заблокирован (причина в detail)
MERGED = "merged"          # владелец нажал Merge
AUTO_MERGED = "auto-merged"  # влит автомержем (пишет bot.try_auto_merge)
PR_CLOSED = "pr-closed"    # владелец закрыл PR
COST = "cost"              # во сколько обошлась одна попытка (колонка usd)
BUSY_DETAIL = "исполнитель был занят"  # claim без реальной работы: попыткой не считается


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
    # Пауза перед повтором. Без неё детерминированная ошибка сжигает все попытки
    # за секунды: задача падает, тут же возвращается в очередь, тут же берётся
    # снова. Вживую это выглядело как три одинаковых провала за три секунды и
    # три одинаковых сообщения владельцу.
    RETRY_AFTER = 120.0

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
        """Перевод старой базы на составные ключи.

        Ключ нельзя поменять через ALTER TABLE, поэтому таблицу пересобираем.
        Старые строки не знают своего репозитория — им остаётся пустой, и это
        честно: куда они относились, в базе не записано.
        """
        self._add_missing("tasks", ("repo", "base"))
        self._add_missing("events", ("repo",))
        self._add_missing("projects", ("test_cmd", "form_action", "mode", "approved_images"))
        # Пик памяти — число, а не текст: иначе сравнивать его в запросах пришлось
        # бы разбором строки, а разбор рано или поздно разойдётся с тем, кто пишет.
        self._add_missing("tasks", ("peak_mb",), "REAL NOT NULL DEFAULT 0")
        # Цена попытки лежит числом в событии: «сумма по дням» не отвечает на
        # вопрос, сколько стоила именно эта задача.
        self._add_missing("events", ("usd",), "REAL NOT NULL DEFAULT 0")
        if self._primary_key("tasks") != ["repo", "issue"]:
            self._rebuild_tasks()
        if self._primary_key("approvals") != ["id"]:
            self._rebuild_approvals()
        # Сайт ли это: после Merge сайту нужна ссылка, остальным — нет. После
        # перестройки approvals, а не до: она пересоздаёт таблицу по старому списку.
        self._add_missing("approvals", ("site",), "INTEGER NOT NULL DEFAULT 0")

    def _add_missing(self, table: str, columns: tuple[str, ...],
                     kind: str = "TEXT NOT NULL DEFAULT ''") -> None:
        have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
        for column in columns:
            if column not in have:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def _primary_key(self, table: str) -> list[str]:
        rows = [r for r in self.db.execute(f"PRAGMA table_info({table})") if r["pk"]]
        return [r["name"] for r in sorted(rows, key=lambda r: r["pk"])]

    def _rebuild_tasks(self) -> None:
        logger.info("Перевожу таблицу задач на ключ (репозиторий, номер)")
        self.db.executescript("""
            ALTER TABLE tasks RENAME TO tasks_old;
            CREATE TABLE tasks (
                repo TEXT NOT NULL DEFAULT '', issue INTEGER NOT NULL,
                title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                base TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                PRIMARY KEY (repo, issue));
            INSERT INTO tasks (repo, issue, title, body, status, attempts, base,
                               created_at, updated_at)
                SELECT repo, issue, title, body, status, attempts, base,
                       created_at, updated_at FROM tasks_old;
            DROP TABLE tasks_old;
            CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, created_at);
        """)

    def _rebuild_approvals(self) -> None:
        logger.info("Перевожу таблицу одобрений на ключ (репозиторий, PR)")
        has_repo = "repo" in {r["name"] for r in self.db.execute("PRAGMA table_info(approvals)")}
        repo_col = "repo" if has_repo else "''"
        self.db.executescript(f"""
            ALTER TABLE approvals RENAME TO approvals_old;
            CREATE TABLE approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repo TEXT NOT NULL DEFAULT '', pr INTEGER NOT NULL,
                sha TEXT NOT NULL, issue INTEGER, created_at REAL NOT NULL,
                UNIQUE (repo, pr));
            INSERT INTO approvals (repo, pr, sha, issue, created_at)
                SELECT {repo_col}, pr, sha, issue, created_at FROM approvals_old;
            DROP TABLE approvals_old;
        """)

    @_locked
    def close(self) -> None:
        self.db.close()

    # --- журнал ---

    @_locked
    def log(self, repo: str, issue: int, kind: str, detail: str = "") -> None:
        self.db.execute(
            "INSERT INTO events (repo, issue, at, kind, detail) VALUES (?,?,?,?,?)",
            (repo, issue, time.time(), kind, detail[:2000]))

    @_locked
    def record_outcome(self, repo: str, issue: int, kind: str, detail: str = "") -> bool:
        """Записать исход один раз за жизнь задачи. False — такое событие уже есть.

        Кнопку можно нажать дважды, а автомерж и кнопка могут столкнуться; в
        метриках каждый исход должен быть одним событием, а не двумя.
        """
        start = self._run_start(repo, issue)
        if self.db.execute("SELECT 1 FROM events WHERE repo=? AND issue=? AND kind=? AND id>?",
                           (repo, issue, kind, start)).fetchone():
            return False
        self.log(repo, issue, kind, detail)
        return True

    @_locked
    def record_cost(self, repo: str, issue: int, usd: float) -> bool:
        """Записать цену текущей попытки. Нулевую и неизвестную цену не пишем:
        ноль в метрике выглядел бы как «бесплатно», а на деле это «не знаем».
        Одна запись на попытку: ключ — id события claimed, которое её начало."""
        usd = float(usd or 0.0)
        if usd <= 0:
            return False
        claim = self.db.execute(
            "SELECT id FROM events WHERE repo=? AND issue=? AND kind=? ORDER BY id DESC LIMIT 1",
            (repo, issue, CLAIMED)).fetchone()
        key = f"claim:{claim['id']}" if claim else "claim:?"
        if self.db.execute("SELECT 1 FROM events WHERE repo=? AND issue=? AND kind=? AND detail=?",
                           (repo, issue, COST, key)).fetchone():
            return False
        self.db.execute(
            "INSERT INTO events (repo, issue, at, kind, detail, usd) VALUES (?,?,?,?,?,?)",
            (repo, issue, time.time(), COST, key, usd))
        return True

    def _run_start(self, repo: str, issue: int) -> int:
        """id события, с которого началась нынешняя жизнь задачи.

        Заново поставленная задача (`add` после done) начинает с чистого листа:
        её прошлый Merge не должен считаться новым. Возврат по /retry сюда не
        входит — это та же задача, и вмешательство владельца как раз его след.
        """
        row = self.db.execute(
            "SELECT max(id) AS i FROM events WHERE repo=? AND issue=? AND kind='queued'"
            " AND detail=''", (repo, issue)).fetchone()
        return (row["i"] or 0) if row else 0

    @_locked
    def task_facts(self, limit: int = 20) -> list[dict]:
        """Последние задачи со всеми их событиями — сырьё для metrics.compute."""
        rows = self.db.execute(
            "SELECT repo, issue, status FROM tasks ORDER BY updated_at DESC LIMIT ?",
            (limit,)).fetchall()
        facts = []
        for r in rows:
            start = self._run_start(r["repo"], r["issue"])
            events = self.db.execute(
                "SELECT id, kind, detail, usd FROM events WHERE repo=? AND issue=? AND id>=?"
                " ORDER BY id", (r["repo"], r["issue"], start)).fetchall()
            facts.append({"repo": r["repo"], "issue": r["issue"], "status": r["status"],
                          "events": [dict(e) for e in events]})
        return facts

    @_locked
    def last_failure(self, repo: str, issue: int) -> str:
        """Чем кончилась прошлая попытка. Без этого агент повторяет свою же ошибку."""
        row = self.db.execute(
            "SELECT detail FROM events WHERE repo=? AND issue=?"
            " AND kind IN ('failed','exhausted') ORDER BY id DESC LIMIT 1",
            (repo, issue)).fetchone()
        return (row["detail"] or "") if row else ""

    @_locked
    def recent_events(self, limit: int = 15) -> list[sqlite3.Row]:
        """Последнее, что происходило в системе, независимо от задачи."""
        return list(self.db.execute(
            "SELECT repo, issue, kind, detail, at FROM events ORDER BY id DESC LIMIT ?",
            (limit,)))

    @_locked
    def counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, COUNT(*) n FROM tasks GROUP BY status")
        return {r["status"]: r["n"] for r in rows}

    @_locked
    def record_peak(self, repo: str, issue: int, mb: float) -> None:
        """Запомнить пик памяти задачи. Берём наибольшее: попыток может быть несколько."""
        self.db.execute(
            "UPDATE tasks SET peak_mb = max(peak_mb, ?) WHERE repo = ? AND issue = ?",
            (float(mb), repo, issue))

    @_locked
    def stats(self, limit: int = 20) -> dict[str, float | int]:
        """Здоровье системы по последним задачам, а не по всей истории.

        «Сколько прошло из двадцати» говорит о сегодняшнем состоянии; та же доля
        за всё время тонет в давно починенных поломках и выглядит лучше, чем
        есть. Вмешательства владельца считаем отдельно: задача, доведённая
        руками, — это не то же самое, что сделанная сама, хотя в итоге обе done.
        """
        rows = self.db.execute(
            "SELECT repo, issue, status, attempts, peak_mb FROM tasks "
            "ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        if not rows:
            return {"всего": 0}
        keys = [(r["repo"], r["issue"]) for r in rows]
        marks = ",".join("(?,?)" for _ in keys)
        flat = [v for pair in keys for v in pair]
        # Попытки считаем по событиям, а не по полю attempts: оно обнуляется при
        # /retry, и как раз самые мучившиеся задачи выглядели бы безупречно.
        tries = self.db.execute(
            "SELECT count(*) AS n FROM events "
            f"WHERE (repo, issue) IN ({marks}) AND kind = ?", flat + [CLAIMED]).fetchone()["n"]
        hands = self.db.execute(
            "SELECT count(DISTINCT repo || '#' || issue) AS n FROM events "
            f"WHERE (repo, issue) IN ({marks}) AND detail LIKE '%по просьбе владельца%'",
            flat).fetchone()["n"]
        done = sum(1 for r in rows if r["status"] == DONE)
        return {
            "всего": len(rows),
            "прошло": done,
            "сдалось": sum(1 for r in rows if r["status"] == EXHAUSTED),
            "с первой попытки": sum(1 for r in rows if r["status"] == DONE and r["attempts"] <= 1),
            "руками владельца": hands,
            "попыток на задачу": round(tries / len(rows), 1),
            "пик памяти, МБ": round(max((r["peak_mb"] or 0) for r in rows)),
        }

    @_locked
    def history(self, repo: str, issue: int, limit: int = 20) -> list[sqlite3.Row]:
        return list(self.db.execute(
            "SELECT kind, detail, at FROM events WHERE repo=? AND issue=?"
            " ORDER BY id DESC LIMIT ?", (repo, issue, limit)))

    # --- очередь ---

    @_locked
    def add(self, issue: int, title: str, body: str = "", repo: str = "",
            base: str = "") -> bool:
        """Ставит задачу в очередь. False, если она уже есть и ещё не доделана."""
        row = self.db.execute("SELECT status FROM tasks WHERE repo=? AND issue=?",
                              (repo, issue)).fetchone()
        now = time.time()
        if row is not None:
            if row["status"] in ACTIVE:
                return False  # дубль: та же задача уже в работе или ждёт
            self.db.execute(
                "UPDATE tasks SET title=?, body=?, status=?, base=?, updated_at=?"
                " WHERE repo=? AND issue=?",
                (title, body, QUEUED, base, now, repo, issue))
        else:
            self.db.execute(
                "INSERT INTO tasks (repo, issue, title, body, status, attempts, base,"
                " created_at, updated_at) VALUES (?,?,?,?,?,0,?,?,?)",
                (repo, issue, title, body, QUEUED, base, now, now))
        self.log(repo, issue, "queued")
        return True

    @_locked
    def peek(self) -> tuple[str, int] | None:
        """Какую задачу claim взял бы следующей — ничего не меняя (v52)."""
        row = self.db.execute(
            "SELECT repo, issue FROM tasks WHERE status=?"
            "  AND (attempts = 0 OR updated_at <= ?)"
            "  ORDER BY created_at, issue LIMIT 1",
            (QUEUED, time.time() - self.RETRY_AFTER)).fetchone()
        return (row["repo"], row["issue"]) if row else None

    @_locked
    def claim(self) -> StoredTask | None:
        """Берёт самую старую задачу из очереди и помечает её выполняющейся.

        Одним UPDATE, а не чтением с последующей записью: иначе два потока успевают
        прочитать одну и ту же строку и взять задачу дважды.
        """
        now = time.time()
        row = self.db.execute(
            "UPDATE tasks SET status=?, updated_at=? WHERE rowid = ("
            "  SELECT rowid FROM tasks WHERE status=?"
            "    AND (attempts = 0 OR updated_at <= ?)"
            "  ORDER BY created_at, issue LIMIT 1"
            ") RETURNING repo, issue, title, body, attempts, base",
            (RUNNING, now, QUEUED, now - self.RETRY_AFTER)).fetchone()
        if row is None:
            return None
        self.log(row["repo"], row["issue"], CLAIMED, f"попытка {row['attempts'] + 1}")
        return StoredTask(row["issue"], row["title"], row["body"], RUNNING, row["attempts"],
                          row["repo"], row["base"])

    @_locked
    def finish(self, repo: str, issue: int, detail: str = "") -> None:
        self._set(repo, issue, DONE, detail)

    @_locked
    def cancel(self, repo: str, issue: int, detail: str = "") -> None:
        self._set(repo, issue, CANCELLED, detail)

    @_locked
    def fail(self, repo: str, issue: int, detail: str = "") -> int:
        """Отмечает неудачу и возвращает номер попытки. Исчерпав лимит, задача выбывает."""
        row = self.db.execute("SELECT attempts FROM tasks WHERE repo=? AND issue=?",
                              (repo, issue)).fetchone()
        attempts = (row["attempts"] if row else 0) + 1
        # Не исчерпав лимит, задача возвращается в очередь, а не оседает в FAILED.
        # Раньше тут стоял FAILED, и это был тупик: claim() берёт только QUEUED,
        # а recover() знакомые задачи пропускает. Владельцу при этом писали
        # «вернусь к ней позже», и никто не возвращался. Замысел виден по
        # previous_error: прошлая ошибка подкладывается агенту в следующую
        # попытку — код повтора был написан, а попасть в него было нельзя.
        status = EXHAUSTED if attempts >= self.limit else QUEUED
        self.db.execute(
            "UPDATE tasks SET status=?, attempts=?, updated_at=? WHERE repo=? AND issue=?",
            (status, attempts, time.time(), repo, issue))
        # Событие пишем провалом, а не новым статусом: событие говорит, что
        # случилось, статус — что будет дальше. Склеив их, мы потеряли причину
        # провала: last_failure ищет события вида failed, а в них оказалось
        # queued, и агент на второй попытке не узнал бы, на чём споткнулся.
        self.log(repo, issue, EXHAUSTED if attempts >= self.limit else FAILED, detail)
        return attempts

    @_locked
    def add_spend(self, usd: float, day: str = "") -> float:
        """Прибавить стоимость прогона к сегодняшнему счёту и вернуть итог за день."""
        day = day or time.strftime("%Y-%m-%d")
        self.db.execute(
            "INSERT INTO spend(day, usd) VALUES(?, ?) "
            "ON CONFLICT(day) DO UPDATE SET usd = usd + excluded.usd",
            (day, max(0.0, float(usd or 0.0))))
        return self.spent(day)

    @_locked
    def spent(self, day: str = "") -> float:
        """Сколько потрачено за день. Счёт по дню, а не с запуска: бот живёт неделями.

        Под замком, как и всё, что ходит в базу. Без него метод падал с
        «bad parameter or other API misuse» в первую же минуту живого прогона:
        цикл задач теперь не стоит, пока идёт задача, и спрашивал сумму из своего
        потока ровно тогда, когда задача писала в то же соединение из другого.
        Тесты этого не видели — в них цикл и задача по-настоящему не пересекаются.
        """
        day = day or time.strftime("%Y-%m-%d")
        row = self.db.execute("SELECT usd FROM spend WHERE day=?", (day,)).fetchone()
        return float(row["usd"]) if row else 0.0

    @_locked
    def retry(self, repo: str, issue: int) -> str:
        """Вернуть задачу в очередь по просьбе владельца. Возвращает прежний статус.

        Счётчик попыток обнуляется: владелец чинит причину, а не просит ещё раз
        то же самое. Без обнуления исчерпанная задача взялась бы и тут же снова
        выбыла, а `claim` ещё и выждал бы паузу — выглядело бы как «кнопка не
        работает». Идущую задачу не трогаем: её исполняет живой процесс.
        """
        row = self.db.execute("SELECT status FROM tasks WHERE repo=? AND issue=?",
                              (repo, issue)).fetchone()
        if row is None:
            return ""
        if row["status"] in (RUNNING, QUEUED):
            return row["status"]
        self.db.execute(
            "UPDATE tasks SET status=?, attempts=0, updated_at=? WHERE repo=? AND issue=?",
            (QUEUED, time.time(), repo, issue))
        self.log(repo, issue, QUEUED, "возврат в очередь по просьбе владельца")
        return row["status"]

    def _set(self, repo: str, issue: int, status: str, detail: str = "") -> None:
        self.db.execute("UPDATE tasks SET status=?, updated_at=? WHERE repo=? AND issue=?",
                        (status, time.time(), repo, issue))
        self.log(repo, issue, status, detail)

    @_locked
    def requeue_stuck(self) -> list[tuple[str, int]]:
        """После падения посреди работы задача остаётся running. Возвращаем её в очередь,
        но попытку засчитываем: иначе бот будет падать на ней бесконечно."""
        rows = list(self.db.execute(
            "SELECT repo, issue, attempts FROM tasks WHERE status=?", (RUNNING,)))
        back = []
        for r in rows:
            attempts = r["attempts"] + 1
            status = EXHAUSTED if attempts >= self.limit else QUEUED
            self.db.execute(
                "UPDATE tasks SET status=?, attempts=?, updated_at=? WHERE repo=? AND issue=?",
                (status, attempts, time.time(), r["repo"], r["issue"]))
            self.log(r["repo"], r["issue"], "interrupted", f"попытка {attempts}")
            if status == QUEUED:
                back.append((r["repo"], r["issue"]))
        return back

    @_locked
    def pending(self) -> int:
        row = self.db.execute("SELECT COUNT(*) n FROM tasks WHERE status=?", (QUEUED,)).fetchone()
        return row["n"]

    @_locked
    def known(self, repo: str, issue: int) -> bool:
        return self.db.execute("SELECT 1 FROM tasks WHERE repo=? AND issue=?",
                               (repo, issue)).fetchone() is not None

    @_locked
    def attempts(self, repo: str, issue: int) -> int:
        row = self.db.execute("SELECT attempts FROM tasks WHERE repo=? AND issue=?",
                              (repo, issue)).fetchone()
        return row["attempts"] if row else 0

    @_locked
    def exhausted(self, repo: str, issue: int) -> bool:
        return self.attempts(repo, issue) >= self.limit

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

    @_locked
    def set_test_cmd(self, repo: str, cmd: str) -> None:
        """Команда проверки для проекта. Пустая строка — определять автоматически."""
        self.db.execute(
            "INSERT INTO projects (repo, test_cmd, created_at) VALUES (?,?,?)"
            " ON CONFLICT(repo) DO UPDATE SET test_cmd=excluded.test_cmd",
            (repo, cmd.strip(), time.time()))

    @_locked
    def set_form_action(self, repo: str, url: str) -> None:
        """Куда сайт проекта отправляет заявки. Пусто — формы не делаем."""
        self.db.execute(
            "INSERT INTO projects (repo, form_action, created_at) VALUES (?,?,?)"
            " ON CONFLICT(repo) DO UPDATE SET form_action=excluded.form_action",
            (repo, url, time.time()))

    @_locked
    def form_action(self, repo: str) -> str:
        row = self.db.execute("SELECT form_action FROM projects WHERE repo=?",
                              (repo,)).fetchone()
        return (row["form_action"] or "") if row else ""

    @_locked
    def set_mode(self, repo: str, mode: str) -> None:
        """Режим проекта: DEMO, STAGING или PRODUCTION. Задаёт только владелец."""
        self.db.execute(
            "INSERT INTO projects (repo, mode, created_at) VALUES (?,?,?)"
            " ON CONFLICT(repo) DO UPDATE SET mode=excluded.mode",
            (repo, mode, time.time()))

    @_locked
    def mode(self, repo: str) -> str:
        """Режим проекта. Не задан — DEMO: так вели себя проекты до появления режимов."""
        row = self.db.execute("SELECT mode FROM projects WHERE repo=?", (repo,)).fetchone()
        return (row["mode"] or "DEMO") if row else "DEMO"

    @_locked
    def set_approved_images(self, repo: str, shas: "set[str] | list[str]") -> None:
        """Снимки, которые владелец подтвердил. Список заменяется целиком: заменённая
        картинка получает новый хеш и подтверждения не наследует."""
        value = ",".join(sorted({x.lower() for x in shas}))
        self.db.execute(
            "INSERT INTO projects (repo, approved_images, created_at) VALUES (?,?,?)"
            " ON CONFLICT(repo) DO UPDATE SET approved_images=excluded.approved_images",
            (repo, value, time.time()))

    @_locked
    def approved_images(self, repo: str) -> set[str]:
        row = self.db.execute("SELECT approved_images FROM projects WHERE repo=?",
                              (repo,)).fetchone()
        return {x for x in (row["approved_images"] or "").split(",") if x} if row else set()

    @_locked
    def test_cmd(self, repo: str) -> str:
        row = self.db.execute("SELECT test_cmd FROM projects WHERE repo=?",
                              (repo,)).fetchone()
        return (row["test_cmd"] or "") if row else ""

    # --- одобренные PR: кнопка Merge переживает перезапуск ---

    @_locked
    def remember_plan(self, repo: str, request: str, proposals: str) -> int:
        """Кладёт предложенный план и возвращает id для кнопки.

        План живёт в базе, а не в памяти процесса: между показом списка и
        нажатием кнопки бот может перезапуститься, и терять при этом работу
        агента обидно — она стоила денег.
        """
        cur = self.db.execute(
            "INSERT INTO plans (repo, request, proposals, created_at) VALUES (?,?,?,?)",
            (repo, request, proposals, time.time()))
        return int(cur.lastrowid)

    @_locked
    def plan(self, plan_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT id, repo, request, proposals, created_at FROM plans WHERE id=?",
            (plan_id,)).fetchone()

    @_locked
    def drop_plan(self, plan_id: int) -> None:
        """План отработал или отменён. Повторное нажатие кнопки ничего не создаст."""
        self.db.execute("DELETE FROM plans WHERE id=?", (plan_id,))

    @_locked
    def remember_pr(self, repo: str, pr: int, issue: int | None = None) -> int:
        """Запоминает открытый PR и возвращает его короткий id.

        Этот id и уезжает в кнопки Telegram. Номер PR для этого не годится: в двух
        проектах легко окажется PR с одним номером, и кнопка не будет знать, чей он.
        """
        self.db.execute(
            "INSERT INTO approvals (repo, pr, sha, issue, created_at) VALUES (?,?,'',?,?)"
            " ON CONFLICT(repo, pr) DO UPDATE SET issue=excluded.issue",
            (repo, pr, issue, time.time()))
        return self.db.execute("SELECT id FROM approvals WHERE repo=? AND pr=?",
                               (repo, pr)).fetchone()["id"]

    @_locked
    def approve(self, repo: str, pr: int, sha: str, issue: int | None = None,
                site: bool = False) -> int:
        """Разрешает влить именно этот коммит. Другой коммит — другое решение."""
        self.db.execute(
            "INSERT INTO approvals (repo, pr, sha, issue, created_at, site) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(repo, pr) DO UPDATE SET sha=excluded.sha,"
            " issue=excluded.issue, created_at=excluded.created_at, site=excluded.site",
            (repo, pr, sha, issue, time.time(), int(site)))
        return self.db.execute("SELECT id FROM approvals WHERE repo=? AND pr=?",
                               (repo, pr)).fetchone()["id"]

    @_locked
    def approval(self, approval_id: int) -> sqlite3.Row | None:
        """Всё про PR по его короткому id: репозиторий, номер, одобренный коммит, возраст."""
        return self.db.execute(
            "SELECT id, repo, pr, sha, issue, created_at, site FROM approvals WHERE id=?",
            (approval_id,)).fetchone()

    @_locked
    def approved_sha(self, repo: str, pr: int) -> str | None:
        row = self.db.execute("SELECT sha FROM approvals WHERE repo=? AND pr=?",
                              (repo, pr)).fetchone()
        return (row["sha"] or None) if row else None

    @_locked
    def drop_approval(self, approval_id: int) -> None:
        """Снимает одобрение, но запись о PR оставляет: кнопка «Закрыть» ещё нужна."""
        self.db.execute("UPDATE approvals SET sha='' WHERE id=?", (approval_id,))
