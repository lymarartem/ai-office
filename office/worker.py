"""Воркер: берёт задачу, запускает агента в отдельной ветке, гоняет тесты, открывает PR.

Агент (Claude Code в headless-режиме) только редактирует файлы.
Git, push и PR делает сам воркер — у агента нет доступа к токену GitHub.
"""
import asyncio
import fnmatch
import json
import logging
import os
import re
import shlex
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from office.config import Settings
from office.github import GitHub
from office.secrets import scan as scan_secrets

logger = logging.getLogger(__name__)

# Что агенту разрешено без вопросов. Ни git push, ни сети, ни rm -rf.
ALLOWED_TOOLS = [
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(python -m pytest:*)", "Bash(pytest:*)",
    "Bash(git status)", "Bash(git diff:*)", "Bash(ls:*)",
]

WEBCHECK = Path(__file__).resolve().parent / "webcheck.py"


def repo_slug(repo: str) -> str:
    """owner/name → owner__name: имя папки, безопасное и для Windows."""
    return repo.replace("/", "__").replace("\\", "__")


@dataclass
class Task:
    issue_number: int
    title: str
    body: str = ""
    repo: str = ""          # пусто = репозиторий из .env
    base_branch: str = ""   # пусто = ветка из .env
    previous_error: str = ""  # чем кончилась прошлая попытка, если она была

    @property
    def branch(self) -> str:
        return f"agent/issue-{self.issue_number}"


@dataclass
class Result:
    ok: bool
    summary: str = ""
    tests_passed: bool | None = None
    tests_output: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    error: str = ""
    cancelled: bool = False
    head_sha: str = ""  # коммит, который проверили и запушили: только его можно смёржить
    gate_touched: list[str] = field(default_factory=list)  # что агент поменял в «гейте»
    warnings: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)

    @property
    def mergeable(self) -> bool:
        """Кнопка Merge нужна только если тесты зелёные, гейт не тронут и известен коммит."""
        return bool(self.ok and self.pr_number and self.head_sha
                    and self.tests_passed is True and not self.gate_touched)


# --- гейт: то, чем мы проверяем агента, агент менять не должен ---

GATE_CONFIG = {"pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py"}
GATE_ENV = {"CLAUDE.md", "Dockerfile.agent", "setup.ps1", "BRIEF.md"}
_STATUS = re.compile(r"^[ACDMRTUXB]\d*$")


def _is_test_file(name: str) -> bool:
    return fnmatch.fnmatch(name, "test_*.py") or fnmatch.fnmatch(name, "*_test.py")


def gate_violations(changes: list[tuple[str, str]]) -> list[str]:
    """Какие из изменений агента подрывают проверку. changes — пары (статус git, путь).

    Новые файлы test_*.py можно. Менять или удалять существующие тесты, настройки pytest,
    CI, зависимости, CLAUDE.md и окружение агента нельзя: тогда Merge блокируется и PR
    остаётся на ручное ревью. Это не защита от всего (код может обмануть тесты и косвенно),
    а способ сделать самую простую подмену видимой.
    """
    bad = []
    for status, path in changes:
        p = path.replace("\\", "/")
        name = p.rsplit("/", 1)[-1]
        in_tests = any(part in ("tests", "test") for part in p.split("/")[:-1])
        added = status.startswith("A")
        if p.startswith(".github/"):
            reason = "CI"
        elif name in GATE_CONFIG:
            reason = "настройки тестов"
        elif name in GATE_ENV:
            reason = "правила агента и окружение"
        elif fnmatch.fnmatch(name, "requirements*.txt"):
            reason = "зависимости"
        elif _is_test_file(name) or in_tests:
            if added and _is_test_file(name):
                continue  # новый тест — это нормально
            reason = ("тест удалён" if status.startswith("D")
                      else "в tests/ добавлен не тест" if added else "тест изменён")
        else:
            continue
        bad.append(f"{p} — {reason}")
    return bad


MAX_CHANGED_FILES = 60
MAX_DELETED_FILES = 5


def scale_violations(changes: list[tuple[str, str]]) -> list[str]:
    """Правка не по размеру задачи. Удаление опаснее всего: его агент делает руками,
    и восстановить файл после мёржа сложнее, чем откатить добавление."""
    deleted = [p for s, p in changes if s.startswith("D")]
    added = [p for s, p in changes if s.startswith("A")]
    problems = []
    if len(deleted) > MAX_DELETED_FILES:
        shown = ", ".join(deleted[:5])
        problems.append(f"удалено файлов: {len(deleted)} ({shown}…) — это слишком много")
    elif deleted and len(deleted) > len(added) + 3:
        problems.append(f"удалено больше, чем добавлено ({len(deleted)} против {len(added)})")
    if len(changes) > MAX_CHANGED_FILES:
        problems.append(f"затронуто файлов: {len(changes)} — правка шире задачи")
    return problems


def self_edit_warnings(changes: list[tuple[str, str]]) -> list[str]:
    """Правки кода самого бота не блокируют Merge (так бот развивает себя), но заметны."""
    if any(path.replace("\\", "/").startswith("office/") for _, path in changes):
        return ["изменён код самого бота (office/), проверь diff"]
    return []


def parse_name_status(raw: str) -> list[tuple[str, str]]:
    """Разбор `git diff --name-status -z`: статус и путь идут парами через NUL."""
    tokens = raw.split("\0")
    out, i = [], 0
    while i < len(tokens) - 1:
        if _STATUS.match(tokens[i]) and tokens[i + 1]:
            out.append((tokens[i], tokens[i + 1]))
            i += 2
        else:
            i += 1  # посторонний текст (предупреждение git) — пропускаем
    return out


COMMON_RULES = (
    "1. Сначала прочитай CLAUDE.md в корне репозитория и следуй ему.\n"
    "2. Делай минимальное изменение, которое решает задачу.\n"
)
TAIL_RULES = (
    "Не делай git commit и git push — это сделает система.\n"
    "В конце коротко напиши, что изменил и почему.\n"
)
CODE_RULES = (
    "3. Если меняешь логику — добавь тесты НОВЫМ файлом tests/test_*.py. "
    "Существующие тесты, conftest.py, настройки pytest, CI, зависимости и CLAUDE.md "
    "не меняй и не удаляй: если для задачи это нужно, объясни почему в итоге.\n"
    "4. Запусти тесты и убедись, что они проходят.\n"
    "5. "
)
SITE_RULES = (
    "3. Это сайт. Пиши обычные HTML, CSS и, если нужно, немного JS без сборщиков "
    "и внешних библиотек — страница должна открываться двойным кликом по файлу.\n"
    "4. Обязательно: у страницы непустой <title>, у <html> есть lang, "
    "есть <meta name=\"viewport\">, все ссылки и картинки ведут на существующие файлы, "
    "у <img> есть alt. Текста-заглушки вроде lorem ipsum остаться не должно — "
    "лучше напиши осмысленный текст на языке сайта.\n"
    "5. Вёрстка должна нормально выглядеть на телефоне: это проверяется.\n"
    "6. "
)


def previous_attempt_block(error: str, limit: int = 1200) -> str:
    """Прошлая неудача в промпте: иначе агент честно повторит ту же ошибку."""
    text = (error or "").strip()
    if not text:
        return ""
    return ("ВАЖНО. Прошлая попытка по этой задаче провалилась вот так:\n"
            f"{text[-limit:]}\n"
            "Сначала разберись, почему так вышло, и не повторяй эту ошибку. "
            "Если причина не в коде, а в окружении, скажи об этом прямо в итоге.\n\n")


def build_prompt(task: Task, site: bool = False) -> str:
    """Для сайта и для кода правила разные: у лендинга нет и не должно быть pytest."""
    rules = COMMON_RULES + (SITE_RULES if site else CODE_RULES) + TAIL_RULES
    return (
        f"Задача из GitHub issue #{task.issue_number}: {task.title}\n\n"
        f"{task.body.strip() or '(описания нет)'}\n\n"
        + previous_attempt_block(task.previous_error)
        + "Правила:\n" + rules
    )


BARE_PYTHON = {"python", "python3", "py", "python.exe", "python3.exe", "py.exe"}


def normalize_test_cmd(cmd: str, interpreter: str) -> str:
    """`TEST_CMD=python -m pytest` указывает на системный Python, где обычно нет pytest
    и зависимостей. Подставляем интерпретатор, которым запущен бот."""
    parts = cmd.split()
    if parts and parts[0].strip('"').lower() in BARE_PYTHON:
        return " ".join([f'"{interpreter}"', *parts[1:]])
    return cmd


TESTS_NOT_RUN = ("no module named pytest", "is not recognized", "not found",
                 "cannot find the path", "errno 2")


def tests_failed_to_start(out: str) -> bool:
    """Отличает «тесты упали» от «тесты не удалось запустить»."""
    low = out.lower()
    return any(m in low for m in TESTS_NOT_RUN)


def split_cmd(cmd: str, resolve: bool = True) -> list[str]:
    """Разбивает команду. resolve=True ищет полный путь (на Windows это claude.cmd)."""
    parts = [x.strip('"') for x in shlex.split(cmd, posix=os.name != "nt")]
    if resolve:
        parts[0] = shutil.which(parts[0]) or parts[0]
    return parts


SANDBOX_HOME = "/home/agent/.claude"


def docker_wrap(cfg: Settings, repo_dir: Path, inner: list[str]) -> list[str]:
    """Запуск команды в одноразовом контейнере: видна только папка репозитория.

    Сеть остаётся (агенту нужен API Claude), но нет доступа к файлам хоста,
    root-прав и лишних привилегий. Вход Claude живёт в отдельном docker volume.
    """
    args = [
        "docker", "run", "--rm", "-i",
        "-v", f"{repo_dir.resolve()}:/work", "-w", "/work",
        "-v", f"{cfg.docker_auth_volume}:{SANDBOX_HOME}",
        "-e", f"CLAUDE_CONFIG_DIR={SANDBOX_HOME}",
        "-e", "PYTHONUTF8=1",
        "--memory", "2g", "--cpus", "2", "--pids-limit", "512",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
    ]
    if os.getenv("ANTHROPIC_API_KEY"):
        args += ["-e", "ANTHROPIC_API_KEY"]  # значение берётся из окружения, в args не попадает
    return [*args, cfg.docker_image, *inner]


def agent_args(cfg: Settings) -> list[str]:
    """Промпт уходит через stdin: так он не ломается о кавычки и переносы строк в cmd.exe."""
    args = [
        *split_cmd(cfg.agent_cmd, resolve=cfg.sandbox != "docker"), "-p",
        "--output-format", "json",
        "--max-turns", str(cfg.agent_max_turns),
        "--permission-mode", "acceptEdits",
        "--allowedTools", ",".join(ALLOWED_TOOLS),
    ]
    if cfg.agent_model:
        args += ["--model", cfg.agent_model]  # дешевле, чем модель по умолчанию
    return args


def _json_objects(raw: str) -> list[dict]:
    """Все JSON-объекты верхнего уровня в выводе: claude может печатать до них и после."""
    out, depth, start, in_str, esc = [], 0, -1, False, False
    for i, ch in enumerate(raw):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(raw[start:i + 1])
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    return out


def parse_agent_output(raw: str) -> tuple[bool, str]:
    """Достаёт итог из вывода claude -p. Возвращает (успех, текст для владельца).

    Сырой JSON владельцу не показываем: если разобрать не вышло, лучше честно сказать,
    что ответ непонятен, чем вывалить служебную простыню в Telegram.
    """
    if not isinstance(raw, str) or not raw.strip():
        return False, ""
    objects = [o for o in _json_objects(raw) if "result" in o or "is_error" in o]
    if not objects:
        text = raw.strip()
        if text.startswith(("{", "[")) or '"is_error"' in text or '"num_turns"' in text:
            return False, "Агент вернул ответ, который не удалось разобрать."
        return True, text[-1500:]
    data = objects[-1]
    is_error = bool(data.get("is_error")) or data.get("subtype", "success") != "success"
    return not is_error, str(data.get("result", "")).strip()[-1500:]


def redact(text: str, secret: str) -> str:
    return text.replace(secret, "***") if secret else text


class Cancelled(RuntimeError):
    """Владелец отменил задачу из Telegram."""


class Worker:
    def __init__(self, cfg: Settings, gh: GitHub):
        self.cfg = cfg
        self.gh = gh
        self.repo_dir: Path = cfg.workspace / "repo"  # меняется под проект в handle()
        self.started_at: float | None = None   # когда начался текущий шаг
        self.step: str = ""                    # что делаем прямо сейчас
        self._proc = None                      # запущенный процесс, чтобы его можно было убить
        self._cancelled = False

    def cancel(self) -> bool:
        """Убивает текущий процесс агента. True, если было что убивать."""
        self._cancelled = True
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return False
        try:
            proc.kill()
        except ProcessLookupError:
            return False
        return True

    def elapsed(self) -> int:
        return 0 if self.started_at is None else int(time.monotonic() - self.started_at)

    async def _run(self, *args: str, cwd: Path | None = None, timeout: int = 300,
                   check: bool = True, stdin: str | None = None,
                   stdout_only: bool = False) -> tuple[int, str]:
        # UTF-8 для дочерних процессов: на Windows по умолчанию cp1252 и кириллица ломается
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        if self.cfg.thinking_tokens:
            env["MAX_THINKING_TOKENS"] = self.cfg.thinking_tokens
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=str(cwd or self.repo_dir), env=env,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            # для разбора вывода git предупреждения (stderr) в него подмешивать нельзя
            stderr=asyncio.subprocess.DEVNULL if stdout_only else asyncio.subprocess.STDOUT,
        )
        data = stdin.encode("utf-8") if stdin is not None else None
        self._proc = proc
        try:
            out, _ = await asyncio.wait_for(proc.communicate(data), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"Таймаут {timeout}s: {args[0]}")
        finally:
            self._proc = None
        if self._cancelled:
            raise Cancelled("Задача отменена владельцем.")
        text = redact(out.decode("utf-8", errors="replace"), self.cfg.github_token)
        if check and proc.returncode != 0:
            raise RuntimeError(f"{' '.join(args[:3])} → код {proc.returncode}\n{text[-800:]}")
        return proc.returncode, text

    def target(self, task: Task) -> tuple[str, str]:
        """Над каким репозиторием и какой веткой работаем в этой задаче."""
        return (task.repo or self.cfg.github_repo, task.base_branch or self.cfg.base_branch)

    async def prepare_repo(self, task: Task) -> None:
        repo, base = self.target(task)
        if not (self.repo_dir / ".git").exists():
            self.cfg.workspace.mkdir(parents=True, exist_ok=True)
            await self._run("git", "clone",
                            self.gh.clone_url(self.cfg.github_token, repo),
                            str(self.repo_dir), cwd=self.repo_dir.parent, timeout=600)
        await self._run("git", "fetch", "origin", base)
        # Прерванный прогон оставляет рабочую копию грязной, и обычный checkout падает,
        # блокируя все следующие задачи. --force выбрасывает такой мусор.
        await self._run("git", "checkout", "--force", "-B", base, f"origin/{base}")
        await self._run("git", "reset", "--hard", f"origin/{base}")
        await self._run("git", "clean", "-fdx", "-e", ".venv")
        await self._run("git", "checkout", "--force", "-B", task.branch)

    def sandboxed(self, args: list[str]) -> list[str]:
        return docker_wrap(self.cfg, self.repo_dir, args) if self.cfg.sandbox == "docker" else args

    def looks_like_site(self) -> bool:
        """Статический сайт: html есть, а тестов нет."""
        if (self.repo_dir / "tests").exists():
            return False
        return any(self.repo_dir.glob("**/*.html")) or any(self.repo_dir.glob("*.htm"))

    async def run_tests(self) -> tuple[bool | None, str]:
        if self.looks_like_site():
            # у лендинга нет pytest, но «готово» всё равно надо чем-то подтверждать
            code, out = await self._run(sys.executable, str(WEBCHECK), str(self.repo_dir),
                                        timeout=120, check=False)
            return code == 0, out[-1500:]
        if not (self.repo_dir / "tests").exists():
            return None, "Ни тестов, ни html — проверять нечего."
        test_cmd = normalize_test_cmd(self.cfg.test_cmd, sys.executable)
        if self.cfg.sandbox == "docker":
            # в чистом контейнере сначала ставим зависимости проекта
            cmd = ["sh", "-c", "if [ -f requirements.txt ]; then pip install -q -r requirements.txt; "
                               f"fi; {test_cmd}"]
        else:
            cmd = split_cmd(test_cmd)
        code, out = await self._run(*self.sandboxed(cmd), timeout=600, check=False)
        if code != 0 and tests_failed_to_start(out):
            return None, "Не удалось запустить тесты:\n" + out[-1500:]
        return code == 0, out[-1500:]

    async def changed_files(self, base_sha: str) -> list[tuple[str, str]]:
        """Всё, что агент изменил относительно базового коммита (в индексе, после git add -A)."""
        _, raw = await self._run("git", "diff", "--cached", "--name-status", "--no-renames",
                                 "-z", base_sha, stdout_only=True)
        return parse_name_status(raw)

    async def handle(self, task: Task) -> Result:
        res = Result(ok=False)
        self._cancelled = False
        self.started_at = time.monotonic()
        repo, base = self.target(task)
        # у каждого проекта своя папка: клоны не перетирают друг друга
        self.repo_dir = self.cfg.workspace / "repos" / repo_slug(repo)
        self.repo_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.step = "готовлю репозиторий"
            res.log.append("Готовлю репозиторий")
            await self.prepare_repo(task)
            _, base_sha = await self._run("git", "rev-parse", "HEAD", stdout_only=True)
            base_sha = base_sha.strip()

            self.step = "агент пишет код"
            res.log.append("Агент работает")
            code, out = await self._run(*self.sandboxed(agent_args(self.cfg)),
                                        stdin=build_prompt(task, self.looks_like_site()),
                                        timeout=self.cfg.agent_timeout, check=False)
            agent_ok, res.summary = parse_agent_output(out)
            if code != 0 or not agent_ok:
                res.error = f"Агент завершился с ошибкой:\n{res.summary or out[-800:]}"
                return res

            _, status = await self._run("git", "status", "--porcelain")
            if not status.strip():
                res.error = "Агент ничего не изменил."
                return res

            self.step = "гоняю тесты"
            res.log.append("Запускаю тесты")
            res.tests_passed, res.tests_output = await self.run_tests()

            await self._run("git", "add", "-A")
            changes = await self.changed_files(base_sha)

            # Досмотр до коммита: отправленный в публичный репозиторий ключ уже не вернуть
            if leaks := scan_secrets(self.repo_dir, changes):
                await self._run("git", "reset", "HEAD", "--", ".", check=False)
                res.error = ("🚨 Ничего не отправил: в изменениях нашлось то, "
                             "чего в репозитории быть не должно.\n"
                             + "\n".join(f"- {x}" for x in leaks[:10]))
                return res

            res.gate_touched = gate_violations(changes) + scale_violations(changes)
            res.warnings = self_edit_warnings(changes)
            await self._run("git", "-c", "user.name=AI Office Agent",
                            "-c", "user.email=agent@ai-office.local",
                            "commit", "-m", f"agent: {task.title} (#{task.issue_number})")
            _, sha = await self._run("git", "rev-parse", "HEAD", stdout_only=True)
            res.head_sha = sha.strip()
            await self._run("git", "push", "--force", "-u", "origin", task.branch, timeout=300)

            tests_line = {True: "✅ тесты прошли", False: "❌ тесты упали",
                          None: "⚪ тесты не прогонялись"}[res.tests_passed]
            if res.tests_passed is not True and res.tests_output:
                tests_line += "\n\n```\n" + res.tests_output[-2000:] + "\n```"
            self.step = "открываю PR"
            notes = [tests_line, f"коммит `{res.head_sha[:7]}`"]
            if res.gate_touched:
                notes.append("🔒 агент тронул проверки, Merge из Telegram заблокирован:\n"
                             + "\n".join(f"- {x}" for x in res.gate_touched))
            notes += [f"⚠️ {w}" for w in res.warnings]
            pr = self.gh.create_pr(
                head=task.branch, base=base, repo=repo,
                title=f"[agent] {task.title}",
                body=f"Closes #{task.issue_number}\n\n{res.summary}\n\n---\n" + "\n".join(notes),
            )
            res.pr_number, res.pr_url = pr["number"], pr["url"]
            res.ok = True
        except Cancelled as e:
            res.cancelled = True
            res.error = str(e)
        except Exception as e:  # noqa: BLE001 — любая ошибка уходит владельцу в Telegram
            logger.exception("Задача #%s упала", task.issue_number)
            res.error = redact(str(e), self.cfg.github_token)
        finally:
            self.step = ""
            self.started_at = None
        return res
