"""Воркер: берёт задачу, запускает агента в отдельной ветке, гоняет тесты, открывает PR.

Агент (Claude Code в headless-режиме) только редактирует файлы.
Git, push и PR делает сам воркер — у агента нет доступа к токену GitHub.
"""
import asyncio
import json
import logging
import os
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
    log: list[str] = field(default_factory=list)


def build_prompt(task: Task) -> str:
    return (
        f"Задача из GitHub issue #{task.issue_number}: {task.title}\n\n"
        f"{task.body.strip() or '(описания нет)'}\n\n"
        "Правила:\n"
        "1. Сначала прочитай CLAUDE.md в корне репозитория и следуй ему.\n"
        "2. Делай минимальное изменение, которое решает задачу.\n"
        "3. Если меняешь логику — добавь или обнови тесты в tests/.\n"
        "4. Запусти тесты и убедись, что они проходят.\n"
        "5. Не делай git commit и git push — это сделает система.\n"
        "6. В конце коротко напиши, что изменил и почему."
    )


def split_cmd(cmd: str) -> list[str]:
    """Разбивает команду и находит полный путь к программе (на Windows это claude.cmd)."""
    parts = [x.strip('"') for x in shlex.split(cmd, posix=os.name != "nt")]
    parts[0] = shutil.which(parts[0]) or parts[0]
    return parts


def agent_args(cfg: Settings) -> list[str]:
    """Промпт уходит через stdin: так он не ломается о кавычки и переносы строк в cmd.exe."""
    return [
        *split_cmd(cfg.agent_cmd), "-p",
        "--output-format", "json",
        "--max-turns", str(cfg.agent_max_turns),
        "--permission-mode", "acceptEdits",
        "--allowedTools", ",".join(ALLOWED_TOOLS),
    ]


def parse_agent_output(raw: str) -> tuple[bool, str]:
    """Достаёт итог из JSON-ответа claude -p. Возвращает (успех, текст)."""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        text = (raw or "").strip()
        return bool(text), text[-1500:]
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
                   check: bool = True, stdin: str | None = None) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=str(cwd or self.repo_dir),
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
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
        await self._run("git", "checkout", "-B", base, f"origin/{base}")
        await self._run("git", "reset", "--hard", f"origin/{base}")
        await self._run("git", "clean", "-fdx", "-e", ".venv")
        await self._run("git", "checkout", "-B", task.branch)

    async def run_tests(self) -> tuple[bool | None, str]:
        if not (self.repo_dir / "tests").exists():
            return None, "Папки tests/ нет — тесты пропущены."
        code, out = await self._run(*split_cmd(self.cfg.test_cmd), timeout=600, check=False)
        return code == 0, out[-1500:]

    async def handle(self, task: Task) -> Result:
        res = Result(ok=False)
        try:
            res.log.append("Готовлю репозиторий")
            await self.prepare_repo(task)

            res.log.append("Агент работает")
            code, out = await self._run(*agent_args(self.cfg), stdin=build_prompt(task),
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
            await self._run("git", "-c", "user.name=AI Office Agent",
                            "-c", "user.email=agent@ai-office.local",
                            "commit", "-m", f"agent: {task.title} (#{task.issue_number})")
            await self._run("git", "push", "--force", "-u", "origin", task.branch, timeout=300)

            tests_line = {True: "✅ тесты прошли", False: "❌ тесты упали",
                          None: "⚪ тестов нет"}[res.tests_passed]
            pr = self.gh.create_pr(
                head=task.branch, base=self.cfg.base_branch,
                title=f"[agent] {task.title}",
                body=f"Closes #{task.issue_number}\n\n{res.summary}\n\n---\n{tests_line}",
            )
            res.pr_number, res.pr_url = pr["number"], pr["url"]
            res.ok = True
        except Exception as e:  # noqa: BLE001 — любая ошибка уходит владельцу в Telegram
            logger.exception("Задача #%s упала", task.issue_number)
            res.error = redact(str(e), self.cfg.github_token)
        return res
