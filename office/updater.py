"""Самообновление бота (v50): сторож сам ставит свежий `main`.

Раньше после каждого merge владелец руками делал git pull, искал процессы и
перезапускал сторожа — и дважды спотыкался. Теперь это делает сторож, но
осторожно, по шагам:

1. Раз в UPDATE_EVERY смотрит origin/main. Обновляемся, только если:
   - рабочая папка чистая (никаких своих правок владельца не трогаем);
   - новый коммит — прямой потомок текущего (только fast-forward);
   - requirements*.txt не менялись (ставить пакеты сам не берусь);
   - CI на GitHub по этому коммиту зелёный;
   - полный pytest прошёл на этом коммите в отдельной копии (git worktree).
2. Просит бота доделать текущие задачи и выйти (файл update.request). Бота
   сторож по-прежнему НЕ убивает: бот выходит сам, когда свободен.
3. Бот вышел — переключает папку на новый коммит и запускает бота.
4. Бот не отметился за VERIFY_WITHIN — откатывается на прежний коммит,
   запускает старую версию и пишет владельцу.

Выключить: AUTO_UPDATE=0 в .env.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

UPDATE_EVERY = 600.0          # как часто смотреть origin/main
DRAIN_LIMIT = 2 * 3600.0      # дольше бот задачи не доделывает — отменяем обновление
VERIFY_WITHIN = 180.0         # за столько новая версия должна отметиться
TEST_TIMEOUT = 1200.0

REQUEST = "update.request"
IDLE, DRAINING, VERIFYING = "idle", "draining", "verifying"


def enabled() -> bool:
    return os.environ.get("AUTO_UPDATE", "1").strip().lower() not in ("0", "false", "no", "off")


def request_path(workspace: Path) -> Path:
    return workspace / REQUEST


def update_requested(workspace: Path) -> bool:
    """Спрашивает бот: просят ли его выйти ради обновления."""
    return request_path(workspace).exists()


def git_runner(repo: Path) -> Callable[..., tuple[int, str]]:
    # Git ничего не должен спрашивать: отвечать сторожу некому. GIT_ASK_YESNO=false —
    # Git для Windows сам отвечает «нет» на «Deletion of directory … failed. Should I
    # try again? (y/n)» (папку держит OneDrive), а stdin=DEVNULL закрывает остальное.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASK_YESNO": "false"}

    def run(*args: str, cwd: Path | None = None, timeout: float = 120.0) -> tuple[int, str]:
        try:
            p = subprocess.run(list(args), cwd=str(cwd or repo), env=env, timeout=timeout,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
            return p.returncode, (p.stdout + p.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, str(e)
    return run


def version_at(run, sha: str) -> str:
    rc, out = run("git", "show", f"{sha}:office/version.py")
    m = re.search(r'VERSION\s*=\s*"([^"]+)"', out) if rc == 0 else None
    return m.group(1) if m else sha[:7]


@dataclass
class Updater:
    repo: Path
    workspace: Path
    run: Callable[..., tuple[int, str]]
    ci_green: Callable[[str], bool]
    bot_running: Callable[[], bool]
    start_bot: Callable[[], None]
    tell: Callable[[str], object]
    fresh_since: Callable[[float], bool]   # отметился ли бот после этого момента
    python: str = sys.executable
    clock: Callable[[], float] = time.time
    state: str = IDLE
    target: str = ""
    previous: str = ""
    since: float = 0.0
    last_check: float | None = None
    rejected: set[str] = field(default_factory=set)

    # --- шаг ---

    def step(self) -> str:
        """Вызывается сторожем каждый его шаг. Возвращает состояние.

        Пока идёт обновление (DRAINING/VERIFYING), обычный перезапуск сторожа
        не нужен: «бота нет» — это мы его и попросили выйти.
        """
        try:
            if self.state == DRAINING:
                return self._drain()
            if self.state == VERIFYING:
                return self._verify()
            now = self.clock()
            if self.last_check is not None and now - self.last_check < UPDATE_EVERY:
                return IDLE
            self.last_check = now
            return self._look()
        except Exception:  # noqa: BLE001 — обновление не имеет права уронить сторожа
            logger.exception("Шаг самообновления не удался")
            self._clear_request()
            self.state = IDLE
            return IDLE

    @property
    def busy(self) -> bool:
        return self.state in (DRAINING, VERIFYING)

    # --- IDLE: есть ли что ставить ---

    def _look(self) -> str:
        rc, _ = self.run("git", "fetch", "--quiet", "origin", "main", timeout=180)
        if rc:
            return IDLE  # сеть моргнула — посмотрим в следующий раз
        _, head = self.run("git", "rev-parse", "HEAD")
        _, new = self.run("git", "rev-parse", "origin/main")
        if not new or new == head or new in self.rejected:
            return IDLE
        rc, _ = self.run("git", "merge-base", "--is-ancestor", head, new)
        if rc:
            return self._reject(new, "в папке бота коммиты, которых нет в main — "
                                     "обновлять сам не буду, нужен ручной git pull")
        _, dirty = self.run("git", "status", "--porcelain", "--untracked-files=no")
        if dirty:
            return self._reject(new, "в папке бота есть несохранённые правки")
        _, changed = self.run("git", "diff", "--name-only", head, new)
        if any(Path(f).name.startswith("requirements") for f in changed.splitlines()):
            return self._reject(new, "поменялись зависимости (requirements). Поставь "
                                     "руками: git pull, pip install -r requirements.txt")
        if not self.ci_green(new):
            return IDLE  # CI ещё идёт или красный — не отвергаем навсегда, ждём
        ok, why = self._test(new)
        if not ok:
            return self._reject(new, f"тесты на новой версии не прошли: {why}")
        self.target, self.previous, self.since = new, head, self.clock()
        request_path(self.workspace).write_text(new, encoding="utf-8")
        self.state = DRAINING
        self.tell(f"⬇️ Ставлю {version_at(self.run, new)}: CI и тесты зелёные. "
                  "Бот доделает текущие задачи и перезапустится сам.")
        return DRAINING

    def _test(self, sha: str) -> tuple[bool, str]:
        wt = self.workspace / "update-wt"
        if wt.exists():
            self.run("git", "worktree", "remove", "--force", str(wt))
            shutil.rmtree(wt, ignore_errors=True)
        rc, out = self.run("git", "worktree", "add", "--detach", str(wt), sha)
        if rc:
            return False, "не создал копию: " + out[-200:]
        try:
            rc, out = self.run(self.python, "-m", "pytest", "-q", "-x", "-rfE", "tests",
                               cwd=wt, timeout=TEST_TIMEOUT)
            lines = out.strip().splitlines()
            tail = lines[-1] if lines else ""
            # v53: «1 failed» без имени теста ничего не говорит — владелец шёл
            # запускать pytest руками. Называем первые упавшие.
            failed = [ln.split(" - ")[0].replace("FAILED ", "")
                      for ln in lines if ln.startswith(("FAILED ", "ERROR "))][:3]
            why = tail[-200:] + ("; упали: " + ", ".join(failed) if failed else "")
            return rc == 0, why
        finally:
            self.run("git", "worktree", "remove", "--force", str(wt))
            shutil.rmtree(wt, ignore_errors=True)

    def _reject(self, sha: str, why: str) -> str:
        self.rejected.add(sha)
        self.tell(f"⏭ Не обновился до {version_at(self.run, sha)}: {why}.")
        return IDLE

    # --- DRAINING: ждём, пока бот выйдет сам ---

    def _drain(self) -> str:
        if self.bot_running():
            if self.clock() - self.since > DRAIN_LIMIT:
                self._clear_request()
                self.state = IDLE
                self.rejected.add(self.target)
                self.tell("⏭ Обновление отменено: бот два часа не мог освободиться. "
                          "Перезапусти руками, когда задачи закончатся.")
            return DRAINING if self.state == DRAINING else IDLE
        self._clear_request()
        rc, out = self.run("git", "merge", "--ff-only", self.target)
        if rc:
            self.state = IDLE
            self.rejected.add(self.target)
            self.start_bot()
            self.tell(f"⚠️ Не смог переключиться на новую версию ({out[-150:]}). "
                      "Запустил прежнюю.")
            return IDLE
        self.since = self.clock()
        self.start_bot()
        self.state = VERIFYING
        return VERIFYING

    # --- VERIFYING: жива ли новая версия ---

    def _verify(self) -> str:
        if self.fresh_since(self.since):
            self.state = IDLE
            self.tell(f"✅ Обновился до {version_at(self.run, self.target)}.")
            return IDLE
        if self.clock() - self.since < VERIFY_WITHIN:
            return VERIFYING
        self.state = IDLE
        self.rejected.add(self.target)
        if self.bot_running():
            # Процесс есть, но молчит. Убивать не берусь — как и весь сторож.
            self.tell(f"⚠️ {version_at(self.run, self.target)} запустилась, но не "
                      "отмечается. Сам не трогаю: посмотри лог и, если что, откати: "
                      f"git reset --keep {self.previous[:7]}")
            return IDLE
        self.run("git", "reset", "--keep", self.previous)
        self.start_bot()
        self.tell(f"↩️ {version_at(self.run, self.target)} не поднялась, откатился на "
                  f"{version_at(self.run, self.previous)}. Смотри crash.log.")
        return IDLE

    def _clear_request(self) -> None:
        try:
            request_path(self.workspace).unlink()
        except FileNotFoundError:
            pass
