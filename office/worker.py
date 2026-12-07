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
from dataclasses import dataclass, field
from pathlib import Path

from office.config import Settings
from office.github import GitHub

logger = logging.getLogger(__name__)

# Что агенту разрешено без вопросов. Ни git push, ни сети, ни rm -rf.
ALLOWED_TOOLS = [
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(python -m pytest:*)", "Bash(pytest:*)",
    "Bash(git status)", "Bash(git diff:*)", "Bash(ls:*)",
]


@dataclass
class Task:
    issue_number: int
    title: str
    body: str = ""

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
GATE_ENV = {"CLAUDE.md", "Dockerfile.agent", "setup.ps1"}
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


def build_prompt(task: Task) -> str:
    return (
        f"Задача из GitHub issue #{task.issue_number}: {task.title}\n\n"
        f"{task.body.strip() or '(описания нет)'}\n\n"
        "Правила:\n"
        "1. Сначала прочитай CLAUDE.md в корне репозитория и следуй ему.\n"
        "2. Делай минимальное изменение, которое решает задачу.\n"
        "3. Если меняешь логику — добавь тесты НОВЫМ файлом tests/test_*.py. "
        "Существующие тесты, conftest.py, настройки pytest, CI, зависимости и CLAUDE.md "
        "не меняй и не удаляй: если для задачи это нужно, объясни почему в итоге.\n"
        "4. Запусти тесты и убедись, что они проходят.\n"
        "5. Не делай git commit и git push — это сделает система.\n"
        "6. В конце коротко напиши, что изменил и почему."
    )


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
    return [
        *split_cmd(cfg.agent_cmd, resolve=cfg.sandbox != "docker"), "-p",
        "--output-format", "json",
        "--max-turns", str(cfg.agent_max_turns),
        "--permission-mode", "acceptEdits",
        "--allowedTools", ",".join(ALLOWED_TOOLS),
    ]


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


class Worker:
    def __init__(self, cfg: Settings, gh: GitHub):
        self.cfg = cfg
        self.gh = gh
        self.repo_dir: Path = cfg.workspace / "repo"

    async def _run(self, *args: str, cwd: Path | None = None, timeout: int = 300,
                   check: bool = True, stdin: str | None = None,
                   stdout_only: bool = False) -> tuple[int, str]:
        # UTF-8 для дочерних процессов: на Windows по умолчанию cp1252 и кириллица ломается
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=str(cwd or self.repo_dir), env=env,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            # для разбора вывода git предупреждения (stderr) в него подмешивать нельзя
            stderr=asyncio.subprocess.DEVNULL if stdout_only else asyncio.subprocess.STDOUT,
        )
        data = stdin.encode("utf-8") if stdin is not None else None
        try:
            out, _ = await asyncio.wait_for(proc.communicate(data), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"Таймаут {timeout}s: {args[0]}")
        text = redact(out.decode("utf-8", errors="replace"), self.cfg.github_token)
        if check and proc.returncode != 0:
            raise RuntimeError(f"{' '.join(args[:3])} → код {proc.returncode}\n{text[-800:]}")
        return proc.returncode, text

    async def prepare_repo(self, task: Task) -> None:
        base = self.cfg.base_branch
        if not (self.repo_dir / ".git").exists():
            self.cfg.workspace.mkdir(parents=True, exist_ok=True)
            await self._run("git", "clone", self.gh.clone_url(self.cfg.github_token),
                            str(self.repo_dir), cwd=self.cfg.workspace, timeout=600)
        await self._run("git", "fetch", "origin", base)
        # Прерванный прогон оставляет рабочую копию грязной, и обычный checkout падает,
        # блокируя все следующие задачи. --force выбрасывает такой мусор.
        await self._run("git", "checkout", "--force", "-B", base, f"origin/{base}")
        await self._run("git", "reset", "--hard", f"origin/{base}")
        await self._run("git", "clean", "-fdx", "-e", ".venv")
        await self._run("git", "checkout", "--force", "-B", task.branch)

    def sandboxed(self, args: list[str]) -> list[str]:
        return docker_wrap(self.cfg, self.repo_dir, args) if self.cfg.sandbox == "docker" else args

    async def run_tests(self) -> tuple[bool | None, str]:
        if not (self.repo_dir / "tests").exists():
            return None, "Папки tests/ нет — тесты пропущены."
        if self.cfg.sandbox == "docker":
            # в чистом контейнере сначала ставим зависимости проекта
            cmd = ["sh", "-c", "if [ -f requirements.txt ]; then pip install -q -r requirements.txt; "
                               f"fi; {self.cfg.test_cmd}"]
        else:
            cmd = split_cmd(self.cfg.test_cmd)
        code, out = await self._run(*self.sandboxed(cmd), timeout=600, check=False)
        return code == 0, out[-1500:]

    async def changed_files(self, base_sha: str) -> list[tuple[str, str]]:
        """Всё, что агент изменил относительно базового коммита (в индексе, после git add -A)."""
        _, raw = await self._run("git", "diff", "--cached", "--name-status", "--no-renames",
                                 "-z", base_sha, stdout_only=True)
        return parse_name_status(raw)

    async def handle(self, task: Task) -> Result:
        res = Result(ok=False)
        try:
            res.log.append("Готовлю репозиторий")
            await self.prepare_repo(task)
            _, base_sha = await self._run("git", "rev-parse", "HEAD", stdout_only=True)
            base_sha = base_sha.strip()

            res.log.append("Агент работает")
            code, out = await self._run(*self.sandboxed(agent_args(self.cfg)),
                                        stdin=build_prompt(task),
                                        timeout=self.cfg.agent_timeout, check=False)
            agent_ok, res.summary = parse_agent_output(out)
            if code != 0 or not agent_ok:
                res.error = f"Агент завершился с ошибкой:\n{res.summary or out[-800:]}"
                return res

            _, status = await self._run("git", "status", "--porcelain")
            if not status.strip():
                res.error = "Агент ничего не изменил."
                return res

            res.log.append("Запускаю тесты")
            res.tests_passed, res.tests_output = await self.run_tests()

            await self._run("git", "add", "-A")
            changes = await self.changed_files(base_sha)
            res.gate_touched = gate_violations(changes)
            res.warnings = self_edit_warnings(changes)
            await self._run("git", "-c", "user.name=AI Office Agent",
                            "-c", "user.email=agent@ai-office.local",
                            "commit", "-m", f"agent: {task.title} (#{task.issue_number})")
            _, sha = await self._run("git", "rev-parse", "HEAD", stdout_only=True)
            res.head_sha = sha.strip()
            await self._run("git", "push", "--force", "-u", "origin", task.branch, timeout=300)

            tests_line = {True: "✅ тесты прошли", False: "❌ тесты упали",
                          None: "⚪ тестов нет"}[res.tests_passed]
            notes = [tests_line, f"коммит `{res.head_sha[:7]}`"]
            if res.gate_touched:
                notes.append("🔒 агент тронул проверки, Merge из Telegram заблокирован:\n"
                             + "\n".join(f"- {x}" for x in res.gate_touched))
            notes += [f"⚠️ {w}" for w in res.warnings]
            pr = self.gh.create_pr(
                head=task.branch, base=self.cfg.base_branch,
                title=f"[agent] {task.title}",
                body=f"Closes #{task.issue_number}\n\n{res.summary}\n\n---\n" + "\n".join(notes),
            )
            res.pr_number, res.pr_url = pr["number"], pr["url"]
            res.ok = True
        except Exception as e:  # noqa: BLE001 — любая ошибка уходит владельцу в Telegram
            logger.exception("Задача #%s упала", task.issue_number)
            res.error = redact(str(e), self.cfg.github_token)
        return res
