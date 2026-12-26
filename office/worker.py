"""Воркер: берёт задачу, запускает агента в отдельной ветке, гоняет тесты, открывает PR.

Агент (Claude Code в headless-режиме) только редактирует файлы.
Git, push и PR делает сам воркер — у агента нет доступа к токену GitHub.
"""
import asyncio
import base64
import fnmatch
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from office.config import Settings
from office.github import GitHub
from office.proctree import ProcessTree, spawn_kwargs
from office import eol, journal, design, planner, reviewer, testcount
from office.verify import Check, detect
from office.secrets import scan as scan_secrets

logger = logging.getLogger(__name__)

# Что агенту разрешено без вопросов. Ни git push, ни сети, ни rm -rf.
#
# git rm — единственный способ удалить файл. Без него агент не мог убрать
# страницы прежнего клиента, когда на месте старого сайта делали новый: вживую
# три чужие страницы с выдуманными контактами остались в PR и заблокировали
# Merge. git rm трогает только файлы под git внутри репозитория, удаление видно
# в PR, а массовое удаление и удаление тестов ловят scale_violations и шлюз.
# Read, Edit и Write здесь нет намеренно. В рабочей папке они доступны и так (чтение —
# всегда, правки — режим acceptEdits), а голое имя в этом списке открывает их для
# ВСЕГО диска: агент читал .env бота и мог писать в его код. Поиск, наоборот, надо
# назвать, иначе Claude Code его не выдаёт; «./**» оставляет его внутри проекта.
ALLOWED_TOOLS = [
    "Glob(./**)", "Grep(./**)",
    "Bash(python -m pytest:*)", "Bash(pytest:*)",
    "Bash(git status)", "Bash(git diff:*)", "Bash(ls:*)", "Bash(git rm:*)",
]

# Файлы с ключами, которые агенту не открываем нигде, даже внутри проекта. Запрет
# сильнее любого разрешения и действует и на Grep с Glob. Нужен и рабочему агенту,
# и планировщику с ревью: у тех чтение разрешено без границ папки.
# «//» — от корня диска, на Windows это любой диск; «~» — папка владельца.
SECRET_PATHS = (
    "//**/.env", "//**/.env.local", "//**/.env.production", "//**/.git-credentials",
    "//**/*.pem", "//**/id_rsa", "//**/id_ed25519", "~/.ssh/**", "~/.aws/**",
    "~/.config/gh/**", "~/AppData/Roaming/GitHub CLI/**", "~/.claude/.credentials.json",
)
DENIED_TOOLS = [f"{tool}({path})" for path in SECRET_PATHS for tool in ("Read", "Edit")]

# Чем агенту можно прогнать тесты, по стеку проекта. Раньше было только pytest,
# и на npm-проектах агент не мог проверить себя: сайт agency-site получил три
# красных PR подряд (#22–25, #28) из-за ошибок, которые один прогон `npm test`
# показал бы сразу. Только команда тестов, без установки пакетов и без npm run.
# v45: на Windows у Claude Code есть второй шелл — инструмент PowerShell, и
# правило Bash(...) на него не действует. Задача #29 (v44): «оба шелла требуют
# подтверждения на npm test и node» — агент так и не прогнал тесты. Те же
# команды разрешаем и для PowerShell, а в правиле велим звать ровно команду
# через Bash, без cd/&&/пайпов: префиксное правило матчит команду с начала.
_TEST_CMDS: dict[str, list[str]] = {
    "pytest": [],  # уже в ALLOWED_TOOLS
    "npm": ["npm test", "npm test:*", "node --test:*"],
    "go": ["go test:*"],
    "cargo": ["cargo test:*"],
    "composer": ["composer test:*"],
}
TEST_TOOLS: dict[str, list[str]] = {
    kind: [f"{shell}({cmd})" for shell in ("Bash", "PowerShell") for cmd in cmds]
    for kind, cmds in _TEST_CMDS.items()
}


def can_self_test(check: "Check | None") -> bool:
    """Может ли агент сам прогнать проверку этого проекта."""
    return check is not None and check.kind in TEST_TOOLS


# v52: новый проект. В пустом репозитории (только README) или в сайте без тестов
# проверки ещё нет — и агенту не давали даже `npm test`. На konsept-frisor каждая
# задача сдавалась с пунктом «тесты проходят: не подтверждено, запуск недоступен»,
# и Merge блокировался, хотя система следом прогоняла 16 зелёных тестов.
BOOTSTRAP_CHECK = Check("npm", "npm test",
                        "тестов в проекте ещё нет: если есть или создаёшь package.json "
                        "со скриптом test")


EMPTY_REPO_FILES = {"readme.md", "readme", "license", "license.md", ".gitignore",
                    ".gitattributes"}


def is_empty_repo(path: Path) -> bool:
    """В репозитории ещё нет кода: только README, лицензия и служебные файлы."""
    try:
        names = [p.name.lower() for p in Path(path).iterdir() if p.name != ".git"]
    except OSError:
        return False
    return all(n in EMPTY_REPO_FILES for n in names)


def agent_tools(check: "Check | None" = None) -> list[str]:
    return ALLOWED_TOOLS + (TEST_TOOLS.get(check.kind, []) if check else [])


def self_test_rule(check: "Check | None") -> str:
    """Прогон тестов агентом до сдачи. Решает всё равно проверка системы после него."""
    if not can_self_test(check):
        return ""
    if check is BOOTSTRAP_CHECK:
        lead = ("ТЕСТОВ В ПРОЕКТЕ ЕЩЁ НЕТ. Если ты создаёшь (или уже есть) package.json "
                "со скриптом test, ПЕРЕД СДАЧЕЙ прогони `npm test`. ")
    else:
        lead = f"ПЕРЕД СДАЧЕЙ прогони тесты: `{check.cmd}`. "
    return (
        lead + "Запускай инструментом Bash ровно "
        "этой командой — без cd, &&, пайпов и перенаправлений: ты уже в корне проекта, "
        "а разрешение выдано только на голую команду. Не вышло через Bash — та же "
        "голая команда через PowerShell. Если красные — разберись и чини, "
        "потом прогони снова; повторяй, пока не станут зелёными. Падает тест, который "
        "ты сам написал в этой задаче, и ошибся именно тест (например, ищет цифры в "
        "разметке вместе с тегами вроде <h2>) — чини тест. Чужие существующие тесты "
        "не меняй: если такой мешает, оставь его и объясни в итоге. Последней строкой "
        "итога перед приёмкой напиши «ТЕСТЫ: прошли N из M» или «ТЕСТЫ: красные — "
        "причина». После тебя система всё равно прогонит проверку сама.\n"
    )


# План — это чтение и список. Если агент не уложился, он не планирует, а бродит.
PLAN_MAX_TURNS = 20

WEBCHECK = Path(__file__).resolve().parent / "webcheck.py"
BROWSERCHECK = Path(__file__).resolve().parent / "browsercheck.py"
BROWSER_NOT_INSTALLED = 3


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
    tests_ran: int | None = None   # сколько тестов реально выполнилось
    tests_output: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    error: str = ""
    cancelled: bool = False
    head_sha: str = ""  # коммит, который проверили и запушили: только его можно смёржить
    cost_usd: float = 0.0  # во сколько обошёлся прогон агента
    peak_mb: float = 0.0   # сколько памяти съело самое прожорливое дерево задачи
    site_check: bool = False  # проверялись страницы сайта, а не тесты кода
    shots: list[str] = field(default_factory=list)  # снимки сайта: телефон, компьютер
    # Итог проверки в браузере: pass, fail, unknown; пусто — не сайт. Подтверждает
    # только pass: «не установлена» и «не доработала» — это незнание, а не успех.
    browser: str = ""
    turns: int = 0         # сколько ходов он сделал
    gate_touched: list[str] = field(default_factory=list)  # что агент поменял в «гейте»
    warnings: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    unmet: list[str] = field(default_factory=list)   # пункты ТЗ, которые агент не закрыл
    checklist: bool = False                          # отчёт по пунктам вообще был?
    # Откат правок самокритики не подтверждён: в PR может лежать не то, что проверяли.
    rollback_unconfirmed: bool = False
    # Агент отработал без ошибок, но файлы не тронул: чаще всего нужное уже есть в коде.
    # Это итог, а не сбой: повторять тот же запрос по кругу — только платить.
    nothing_to_do: bool = False

    @property
    def tests_count_unknown(self) -> bool:
        """Тесты «прошли», но сколько их выполнилось — неизвестно (формат не узнан).

        Для сайтов счёта нет по природе проверки, поэтому они не в счёт.
        """
        return bool(self.tests_passed is True and not self.site_check
                    and self.tests_ran is None)

    @property
    def mergeable(self) -> bool:
        """Мержим только то, что зелёное, не трогает гейт И закрывает все пункты задачи.

        Проверки webcheck и pytest говорят «сайт не сломан» / «код не сломан».
        Они физически не могут сказать «задачу сделали целиком»: агент может выполнить
        половину ТЗ и оставить всё зелёным. Поэтому последнее слово — за отчётом агента
        по пунктам. Нет отчёта или есть незакрытый пункт — решает человек.
        """
        return bool(self.ok and self.pr_number and self.head_sha
                    and self.tests_passed is True and not self.gate_touched
                    and self.checklist and not self.unmet
                    and not self.rollback_unconfirmed)


# --- гейт: то, чем мы проверяем агента, агент менять не должен ---

GATE_CONFIG = {"pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py"}
GATE_ENV = {"CLAUDE.md", "Dockerfile.agent", "setup.ps1", "BRIEF.md",
            "DESIGN.lock"}
# Файлы зависимостей других стеков: раньше шлюз знал только requirements*.txt, и новый
# пакет в package.json проходил молча. Слово «пакет» агент может выдумать, а установка
# выдуманного имени — это чужой код на ноутбуке владельца.
GATE_DEPS = {"package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
             "npm-shrinkwrap.json", ".npmrc", "Pipfile", "Pipfile.lock", "poetry.lock",
             "uv.lock", "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "composer.json",
             "composer.lock", "Gemfile", "Gemfile.lock"}
_STATUS = re.compile(r"^[ACDMRTUXB]\d*$")


# Как называются тесты в разных стеках. Раньше здесь был только Python, и шлюз
# не узнавал нормальный `csv.test.js`: видел «не-тест внутри test/» и блокировал
# merge. Мы велели агенту следовать правилам его стека и наказали его за это.
TEST_NAMES = (
    "test_*.py", "*_test.py",                      # python
    "*.test.js", "*.test.mjs", "*.test.cjs", "*.test.ts", "*.test.tsx",
    "*.spec.js", "*.spec.mjs", "*.spec.ts", "*.spec.tsx",   # js и ts
    "*_test.go",                                   # go
    "*Test.php",                                   # php
    "*_test.rs", "*_tests.rs",                     # rust
)


def _is_test_file(name: str) -> bool:
    return any(fnmatch.fnmatch(name, p) for p in TEST_NAMES)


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
        elif fnmatch.fnmatch(name, "requirements*.txt") or name in GATE_DEPS:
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


_PKG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
INSTALL_HOOKS = ("preinstall", "install", "postinstall", "prepare")


def _requirement_names(text: str) -> set[str]:
    out = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith(("-r", "-c", "--")):
            continue
        if "://" in line or line.startswith(("-e", "git+")):
            out.add(f"ссылка вместо имени: {line[:80]}")
        elif m := _PKG_NAME.match(line):
            out.add(m.group(0).lower().replace("_", "-"))
    return out


def _package_json_names(text: str) -> set[str]:
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        return {"package.json не разобрался (битый JSON)"}
    out = set()
    if not isinstance(data, dict):
        return out
    for key in ("dependencies", "devDependencies", "optionalDependencies",
                "peerDependencies"):
        deps = data.get(key)
        if isinstance(deps, dict):
            for name, ver in deps.items():
                out.add(name if not (isinstance(ver, str) and "://" in ver)
                        else f"{name} (ссылка вместо версии: {ver[:60]})")
    scripts = data.get("scripts")
    if isinstance(scripts, dict):
        out |= {f"скрипт установки {h}: {str(scripts[h])[:60]}"
                for h in INSTALL_HOOKS if h in scripts}
    return out


def added_dependencies(path: str, old: str, new: str) -> list[str]:
    """Какие имена пакетов (и опасные формы записи) появились в файле зависимостей.
    Умеет requirements*.txt и package.json; для остальных файлов гейт просто блокирует."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    if fnmatch.fnmatch(name, "requirements*.txt"):
        parse = _requirement_names
    elif name == "package.json":
        parse = _package_json_names
    else:
        return []
    return sorted(parse(new) - parse(old))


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
    "Удалить ненужный файл можно только командой `git rm путь/к/файлу`: другие "
    "способы удаления тебе закрыты. Удаляй только то, что требует задача.\n"
    "В конце коротко напиши, что изменил и почему.\n"
    "Затем обязательно выпиши приёмку — отдельной строкой «ПРИЁМКА:», "
    "а под ней по строке на каждое отдельное указание из задачи:\n"
    "- [x] то, что сделал\n"
    "- [ ] то, что НЕ сделал — и одной фразой почему\n"
    "Разбивай задачу на пункты сам, ничего не склеивая: два указания — две строки. "
    "Не сделать пункт — не преступление. Промолчать о том, что пункт не сделан, — "
    "преступление: по этому списку работу принимают.\n"
    "В приёмку идут только требования самой задачи. То, что ты не смог проверить сам "
    "(браузер, телефон, живая отправка почты), не пункт приёмки: напиши это ниже "
    "отдельной строкой «НЕ ПРОВЕРЕНО:» и списком под ней.\n"
)
# Как в этом стеке принято класть тесты. Раньше здесь был зашит один Python:
# правила велели «добавь тесты НОВЫМ файлом tests/test_*.py» и охраняли
# «conftest.py, настройки pytest» — в любой задаче, на любом проекте. Агент
# слушался: на просьбу сделать библиотеку на JavaScript он написал pytest.
# verify.py к тому времени уже умел распознавать npm, go, cargo и composer, а
# инструкция про это не знала. Широту добавили в проверку и забыли в правила.
TEST_LAYOUT: dict[str, str] = {
    "pytest": "НОВЫМ файлом tests/test_*.py",
    "npm": "новым файлом рядом с кодом или в tests/, по правилам раннера проекта",
    "go": "новым файлом *_test.go рядом с кодом",
    "cargo": "новым файлом в tests/ или модулем #[cfg(test)] рядом с кодом",
    "composer": "новым файлом tests/*Test.php",
}


def code_rules(check: "Check | None", run_check: "Check | None" = None) -> str:
    """Правила под стек проекта, а не под тот, на котором написан сам движок."""
    if check is None or check.kind not in TEST_LAYOUT:
        # Пустой репозиторий или незнакомый стек: язык выбирает задача, а не мы.
        where = ("так, как принято для языка, на котором ты пишешь; "
                 "если в репозитории пусто, заведи и настройки запуска тестов")
    else:
        where = TEST_LAYOUT[check.kind]
    return (
        f"3. Если меняешь логику — добавь тесты {where}. "
        "Существующие тесты, их настройки, CI, зависимости и CLAUDE.md "
        "не меняй и не удаляй: если для задачи это нужно, объясни почему в итоге.\n"
        # Требовать запуска нельзя: в неинтерактивной сессии команды просят
        # подтверждения, которое некому дать. Агент честно отмечал пункт
        # невыполненным, а шлюз из-за этого блокировал merge навсегда — виновато
        # было правило, а не агент. Независимая проверка тут даже лучше: тот,
        # кто писал код, не может сам объявить его рабочим.
        + ("4. Тесты прогоняешь сам, как сказано ниже, и чинишь до зелёных. Решает "
           "всё равно отдельная проверка системы после тебя, а не твои слова.\n"
           if can_self_test(run_check) else
           "4. Запускать тесты тебе не нужно: их прогонит отдельная проверка после "
           "тебя, и решает именно её результат, а не твои слова. Пиши так, чтобы "
           "они прошли без твоего участия. Если запуск команд тебе всё же доступен "
           "— прогони; если нет, упущением это не считается.\n") +
        # Свежий репозиторий приходит без .gitignore, а тесты на любом стеке
        # оставляют после себя мусор: __pycache__, node_modules, target, vendor.
        # Сторож такой мусор ловит и валит задачу целиком, съедая попытку. Агент
        # не может знать об этом сторже, поэтому говорим прямо.
        "5. Сгенерированное в репозиторий не коммить: кеши, папки зависимостей, "
        "сборку. Если .gitignore нет — заведи его под свой стек первым делом, "
        "иначе задача не пройдёт приёмку.\n"
        "6. "
    )
SITE_RULES = (
    "3. Это сайт. Пиши обычные HTML, CSS и, если нужно, немного JS без сборщиков "
    "и внешних библиотек — страница должна открываться двойным кликом по файлу.\n"
    "4. Обязательно на каждой странице: непустой <title>, lang у <html>, "
    "<meta name=\"viewport\">, <meta name=\"description\"> с осмысленным описанием, "
    "ровно один <h1>, alt у каждого <img>. Все ссылки и картинки ведут на "
    "существующие файлы.\n"
    "5. Ничего, что выглядит рабочим, но не работает: ссылок href=\"#\" быть не "
    "должно. Текста-заглушки вроде lorem ipsum остаться не должно.\n"
    "6. Факты о бизнесе бери только из задачи: цены, часы работы, адрес, "
    "контакты, имена, цифры вроде «10 лет опыта». Если какого-то нет — не "
    "выдумывай и не бери из примеров вроде example.com: поставь заглушку в "
    "квадратных скобках заглавными буквами — [ЦЕНА], [ЧАСЫ], [АДРЕС], [ТЕЛЕФОН], "
    "[ПОЧТА] — и перечисли их в отчёте. Отзывов, оценок и клиентов, которых тебе "
    "не дали, не пиши вовсе: выдуманный отзыв хуже пустого места.\n"
    "7. Вёрстка должна нормально выглядеть на телефоне: это проверяется.\n"
    "8. BRIEF.md не меняй: это факты от владельца, система записала их туда сама. "
    "Если задача и BRIEF.md расходятся — верь задаче и напиши о расхождении в отчёте.\n"
    "9. "
)


BRIEF_FILE = "BRIEF.md"


def is_brief(task: Task) -> bool:
    """Задача — заполненная анкета /brief: «Сайт для …» с полями заказчика."""
    return (task.title.strip().lower().startswith(("сайт для", "магазин для"))
            and "Город и адрес:" in task.body)


BROWSER_UNKNOWN_WARNING = ("Проверка в браузере не выполнена — автопубликация для этого PR "
                           "отключена. Посмотри сайт сам перед Merge.")


def is_shop(task: Task) -> bool:
    """Задача на витрину: «Магазин для …» с бланком /brief магазин."""
    return task.title.strip().lower().startswith("магазин для")


SHOP_RULES = (
    "МАГАЗИН. Это витрина на статическом хостинге: сервера нет, ключей нет.\n"
    "а) Каталог — файл products.json: список объектов {id, name, price, currency, "
    "image, description, pay_url}. Цена — число, и ТОЛЬКО из BRIEF.md/задачи: "
    "чего там нет, не придумывай, а оставь заглушку [ЦЕНА] в тексте и пропусти "
    "товар в каталоге. Проверка сверяет каждую цену с BRIEF.md.\n"
    "б) Страницы читают products.json через fetch и рисуют карточки; без JS "
    "каталог должен быть виден хотя бы списком в <noscript>.\n"
    "в) Корзина — localStorage посетителя, try/catch вокруг обращений. Итог считай "
    "на странице, но честно скажи, что окончательную сумму подтверждает продавец.\n"
    "г) Оплата: если у товара есть pay_url (https, из брифа) — кнопка «Купить» "
    "ведёт на него. Если нет — кнопка «Заказать» отправляет корзину формой заявки "
    "(правило формы ниже). Не делай вид, что платёж принимается на самом сайте.\n"
    "д) Не выдумывай наличие, доставку, сертификаты подлинности и происхождение "
    "вещей. Если в брифе их нет — напиши в приёмке [ ] и что спросить.\n"
    "е) У каждой картинки alt; фото, которых нет в проекте, не подставляй.\n"
)


def brief_text(task: Task) -> str:
    """BRIEF.md дословно из задачи. Слов от себя здесь нет: это слова владельца."""
    return (f"# Бриф: {task.title.strip()}\n\n"
            f"Записан системой дословно из задачи #{task.issue_number}, то есть со слов "
            "владельца. Это источник фактов о заказчике; агент этот файл не меняет.\n\n"
            f"{task.body.strip()}\n")


def previous_attempt_block(error: str, limit: int = 1200) -> str:
    """Прошлая неудача в промпте: иначе агент честно повторит ту же ошибку."""
    text = (error or "").strip()
    if not text:
        return ""
    return ("ВАЖНО. Прошлая попытка по этой задаче провалилась вот так:\n"
            f"{text[-limit:]}\n"
            "Сначала разберись, почему так вышло, и не повторяй эту ошибку. "
            "Если причина не в коде, а в окружении, скажи об этом прямо в итоге.\n\n")


def form_rule(url: str) -> str:
    """Форма заявки. Статический сайт сам заявку не примет: нужен адрес, куда её
    отправить, и задаёт его владелец (/form). Без адреса форма — декорация, которая
    теряет заявки клиента молча; честнее её не делать и сказать об этом."""
    if url:
        return ("Форма заявки, если она нужна по задаче: <form action=\"" + url + "\" "
                "method=\"POST\">, другого адреса не ставь. Поля с понятными name "
                "(name, email, phone, message), обязательные — с required, у каждого "
                "поля <label>. После отправки посетитель должен понять, что заявка "
                "ушла.\n")
    return ("Если задача просит форму заявки, не делай её: адреса, куда отправлять "
            "заявки, у проекта нет, а <form> без https-адреса в action заявку потеряет. "
            "Тогда отметь этот пункт в приёмке как [ ] с причиной «нет адреса для "
            "заявок — владелец задаёт его командой /form». Если задача формы не просит, "
            "про форму не пиши вообще и в приёмку её не вноси.\n")


def mode_rule(mode: str) -> str:
    """Что агенту можно в режиме проекта. Режим ставит владелец, агент его не меняет."""
    if mode == "DEMO":
        return ""
    return (f"Проект в режиме {mode} (задаёт владелец командой /mode, не ты). Форма "
            "должна отправлять заявки по-настоящему: data-demo не ставь, заглушек "
            "вместо action не оставляй. У каждой картинки в IMAGES.md — паспорт: "
            "`- путь | источник | право | sha256:… | автор:… | дата:… | ии:да/нет`"
            + (", и подтвердить её может только владелец (/images ok)."
               if mode == "PRODUCTION" else ".")
            + " Форма с именем, почтой или телефоном — со ссылкой на страницу "
              "политики конфиденциальности. Аналитику, пиксели, встроенные карты и видео "
              "сам не подключай: они ставят cookies, и без окна согласия это нарушение.\n")


def build_prompt(task: Task, site: bool = False,
                 check: "Check | None" = None, form_url: str = "",
                 mode: str = "DEMO", memory: str = "",
                 run_check: "Check | None" = None) -> str:
    """Для сайта и для кода правила разные: у лендинга нет и не должно быть тестов.

    memory — хвост журнала проекта (office.journal): что бот уже делал в этом
    репозитории. Идёт после задачи и до правил: справка, а не задание."""
    shop = SHOP_RULES if site and is_shop(task) else ""
    looks = design.rules_block() if site else ""
    rules = (COMMON_RULES + (SITE_RULES + looks + shop + form_rule(form_url) + mode_rule(mode)
                             if site else code_rules(check, run_check))
             + self_test_rule(run_check)
             + TAIL_RULES)
    return (
        f"Задача из GitHub issue #{task.issue_number}: {task.title}\n\n"
        f"{task.body.strip() or '(описания нет)'}\n\n"
        + memory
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
    """Отличает «тесты упали» от «тесты не удалось запустить».

    Итоговая строка раннера сильнее слов-примет: «404 not found» в тексте
    упавшего теста раньше превращало красный прогон в «тесты не прогонялись».
    """
    if testcount.has_verdict(out):
        return False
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


# Ревью короче плана: читать нужно изменения, а не весь проект.
REVIEW_MAX_TURNS = 12

DIFF_LIMIT = 60_000  # больше агент всё равно не удержит в голове разом


def review_args(cfg: Settings) -> list[str]:
    """Команда агента для ревью: инструменты только на чтение, как у плана.

    Тот, кто смотрит, не должен иметь возможности править: замечание, тут же
    исправленное тем же агентом, — это не второй взгляд, а продолжение первого.
    """
    args = [
        *split_cmd(cfg.agent_cmd, resolve=cfg.sandbox != "docker"), "-p",
        "--output-format", "json",
        "--max-turns", str(min(cfg.agent_max_turns, REVIEW_MAX_TURNS)),
        "--permission-mode", "plan",
        "--allowedTools", ",".join(reviewer.REVIEW_TOOLS),
        "--disallowedTools", ",".join(DENIED_TOOLS),
    ]
    if (model := cfg.review_model or cfg.agent_model):
        args += ["--model", model]
    return args


def plan_args(cfg: Settings) -> list[str]:
    """Команда агента для планирования: те же настройки, но инструменты только на чтение.

    Записи нет не на словах, а по факту: Edit, Write и Bash агенту не выданы, и
    даже решив что-то поправить, он не сможет. Ходов меньше, чем на работе: план
    — это чтение и список, а не исследование.
    """
    args = [
        *split_cmd(cfg.agent_cmd, resolve=cfg.sandbox != "docker"), "-p",
        "--output-format", "json",
        "--max-turns", str(min(cfg.agent_max_turns, PLAN_MAX_TURNS)),
        "--permission-mode", "plan",
        "--allowedTools", ",".join(planner.PLAN_TOOLS),
        "--disallowedTools", ",".join(DENIED_TOOLS),
    ]
    if (model := cfg.plan_model or cfg.agent_model):
        args += ["--model", model]
    return args


def agent_args(cfg: Settings, check: "Check | None" = None) -> list[str]:
    """Промпт уходит через stdin: так он не ломается о кавычки и переносы строк в cmd.exe."""
    args = [
        *split_cmd(cfg.agent_cmd, resolve=cfg.sandbox != "docker"), "-p",
        "--output-format", "json",
        "--max-turns", str(cfg.agent_max_turns),
        "--permission-mode", "acceptEdits",
        "--allowedTools", ",".join(agent_tools(check)),
        "--disallowedTools", ",".join(DENIED_TOOLS),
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


# Потолок на итог агента — только защита от простыни: описание PR на GitHub
# держит 65 тысяч знаков, а осмысленный отчёт агента в разы короче.
SUMMARY_MAX = 20000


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
        return True, text[-SUMMARY_MAX:]
    data = objects[-1]
    is_error = bool(data.get("is_error")) or data.get("subtype", "success") != "success"
    # Итог целиком: он идёт в описание PR и в разбор приёмки. Резать его здесь
    # хвостом значило терять начало — вживую отчёт в Telegram начался с
    # «css`:**», с середины строки. Для Telegram его режет format_result,
    # и режет с конца, по границе строки.
    return not is_error, str(data.get("result", "")).strip()[:SUMMARY_MAX]


# Пункт приёмки: "- [x] сделал", "* [ ] не сделал", "[x] сделал", "- [X] ..."
_CHECK = re.compile(r"^\s*(?:[-*+]\s*)?\[\s*([xX ])\s*\]\s*(.+?)\s*$")


_HEADER = re.compile(r"^\s*\**\s*([А-ЯЁA-Z][А-ЯЁA-Z ]{2,})\s*:?\s*\**\s*$")


def acceptance_block(summary: str) -> list[str]:
    """Строки приёмки: от «ПРИЁМКА:» до следующего заголовка.

    Границы важны. Ниже агент пишет, чего не смог проверить сам (браузер, телефон) —
    это не пункты задачи, и если считать их невыполненными, Merge не откроется
    никогда: браузера у агента нет и не будет.
    """
    lines = (summary or "").splitlines()
    start = next((i for i, ln in enumerate(lines) if "ПРИЁМКА" in ln.upper()), None)
    if start is None:
        return lines  # старый формат без заголовка: читаем всё, иначе потеряем отчёт
    block = []
    for ln in lines[start + 1:]:
        if _HEADER.match(ln) and "ПРИЁМКА" not in ln.upper():
            break
        block.append(ln)
    return block


def parse_acceptance(summary: str) -> tuple[bool, list[str]]:
    """Отчёт агента по пунктам задачи → (отчёт был, незакрытые пункты).

    Зелёные тесты не значат «задача сделана»: агент может выполнить половину ТЗ,
    ничего при этом не сломав. Единственный, кто знает про оставшуюся половину, —
    сам агент, поэтому мы заставляем его сказать это списком и читаем список здесь.
    """
    done, unmet = False, []
    for line in acceptance_block(summary):
        m = _CHECK.match(line)
        if not m:
            continue
        mark, text = m.group(1), m.group(2).strip()
        if not text:
            continue
        done = True
        if mark == " ":
            unmet.append(text[:200])
    return done, unmet


def parse_agent_cost(raw: str) -> tuple[float, int]:
    """Стоимость и число ходов из вывода claude -p. Нет данных — нули, не падаем.

    Без этих цифр экономия токенов превращается в гадание: непонятно, что помогло.
    """
    if not isinstance(raw, str) or not raw.strip():
        return 0.0, 0
    for data in reversed(list(_json_objects(raw))):
        if "total_cost_usd" in data or "num_turns" in data:
            try:
                cost = float(data.get("total_cost_usd") or 0.0)
            except (TypeError, ValueError):
                cost = 0.0
            try:
                turns = int(data.get("num_turns") or 0)
            except (TypeError, ValueError):
                turns = 0
            return max(cost, 0.0), max(turns, 0)
    return 0.0, 0


def redact(text: str, secret: str) -> str:
    return text.replace(secret, "***") if secret else text


KILL_WAIT = 10  # секунд ждать выхода процесса после снятия дерева; дольше — это UNKNOWN


class CleanupUnknown(RuntimeError):
    """Прошлую остановку подтвердить не удалось: новый агент не запускается."""


CLEANUP_UNKNOWN_MESSAGE = (
    "Не запускаю агента: не удалось подтвердить, что процессы прошлого запуска "
    "остановлены. Проверь диспетчер задач (node.exe). Если само не пройдёт, "
    "перезапусти бота: задание закроется вместе с ним.")


class Cancelled(RuntimeError):
    """Владелец отменил задачу из Telegram."""


# Что дочерний процесс получает из окружения. Всё, чего здесь нет, не передаём.
#
# Повод: `{**os.environ}` отдавал агенту GITHUB_TOKEN и TELEGRAM_BOT_TOKEN. С токеном
# GitHub в руках агент может запушить в main напрямую — тогда ветки, PR, гейт и приёмка
# превращаются в декорацию. Белый список, а не чёрный: чёрный пропустит любую
# переменную, которую мы не предусмотрели.
ENV_KEEP = {
    # базовое, без чего процесс не запустится
    "path", "pathext", "home", "userprofile", "shell", "term", "os",
    "lang", "lc_all", "user", "username", "logname", "numberofprocessors",
    # временные папки
    "tmpdir", "temp", "tmp",
    # Windows
    "systemroot", "systemdrive", "windir", "comspec", "appdata", "localappdata",
    "programfiles", "programfiles(x86)", "programdata", "userdomain", "homedrive",
    "homepath", "processor_architecture",
    # где Playwright держит браузеры для проверки сайта; это путь, не секрет.
    # Без него браузер, поставленный не в папку по умолчанию, не находился.
    "playwright_browsers_path",
    # сертификаты и прокси: без них нет сети
    "ssl_cert_file", "ssl_cert_dir", "requests_ca_bundle", "node_extra_ca_certs",
    "curl_ca_bundle", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
}

# Ключи самого агента: без них он не достучится до модели. Это его собственные
# учётные данные, а не чужие секреты владельца.
ENV_KEEP_PREFIX = ("anthropic_", "claude_")


def agent_env(source: dict[str, str] | None = None) -> dict[str, str]:
    """Окружение для дочернего процесса: только разрешённое."""
    src = os.environ if source is None else source
    keep = {}
    for name, value in src.items():
        low = name.lower()
        if low in ENV_KEEP or low.startswith(ENV_KEEP_PREFIX):
            keep[name] = value
    return keep


GIT_HOST = "https://github.com/"
GIT_NETWORK = ("clone", "fetch", "push")


def git_auth_env(token: str, no_hooks: Path) -> dict[str, str]:
    """Доступ к GitHub на одну команду git — через окружение, мимо диска и argv.

    Раньше токен стоял в адресе клона, git сохранял его в .git/config, и агент мог
    прочитать его обычным Read. Заголовок привязан к адресу GitHub, другим хостам он
    не уходит. Хуки выключены: они получили бы это же окружение, а записать хук в
    .git мог код, который агент запускал под видом тестов. Пустых значений здесь быть
    не должно: на Windows пустая переменная может не дойти до git, и он откажется
    работать. Окна входа тоже запрещены — отвечать на них некому.
    """
    if not token:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    pairs = [
        (f"http.{GIT_HOST}.extraHeader", f"Authorization: Basic {basic}"),
        ("core.hooksPath", str(no_hooks)),
    ]
    env = {"GIT_CONFIG_COUNT": str(len(pairs)), "GIT_TERMINAL_PROMPT": "0",
           "GCM_INTERACTIVE": "never"}
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


class Worker:
    def __init__(self, cfg: Settings, gh: GitHub, chosen_check=None, slot: int = 0,
                 lock: asyncio.Lock | None = None, form_action=None,
                 project_mode=None, approved_images=None, project_base=None,
                 add_spend=None):
        self.cfg = cfg
        self.gh = gh
        # Куда сайт проекта шлёт заявки (/form). Как и проверку, берём извне.
        self.form_action = form_action or (lambda repo: "")
        # Режим проекта и подтверждённые владельцем снимки (/mode, /images ok) тоже
        # берутся извне: лежали бы в репозитории, агент правил бы их сам.
        self.project_mode = project_mode or (lambda repo: "DEMO")
        self.approved_images = approved_images or (lambda repo: set())
        # Ветка проекта — для плана: у задачи она записана в самой задаче. Пусто —
        # исполнитель работает сам по себе, без бота, и обновлять копию неоткуда.
        self.project_base = project_base or (lambda repo: "")
        # Счёт за сутки: план и ревью тоже стоят денег, а задача считает только себя.
        self.add_spend = add_spend or (lambda usd: None)
        self.shots_dir: Path | None = None  # куда класть снимки сайта текущей задачи
        self.kill_unconfirmed = False  # снимали дерево, но не подтвердили, что пусто
        # Деревья, чью остановку подтвердить не вышло. Держим их открытыми: по ним
        # можно повторить снятие и спросить, пусто ли. Пока список не пуст,
        # новых агентов не запускаем.
        self._orphans: list[ProcessTree] = []
        self.browser = ""              # итог проверки в браузере последнего прогона
        # Как узнать команду проверки, выбранную владельцем для проекта. Воркер не
        # ходит в базу сам: его дело — запустить, а не решать, где хранится настройка.
        self.chosen_check = chosen_check or (lambda repo: "")
        # Рабочая копия у каждого исполнителя своя. Одна на всех не годится:
        # параллельные задачи переключали бы ветки в одной папке и затирали друг
        # друга. Папка привязана к слоту, а не к задаче, поэтому их ровно столько,
        # сколько исполнителей, и клон переиспользуется, а не делается заново.
        self.slot = slot
        self.repo_dir: Path = cfg.workspace / "repo"  # меняется под проект в handle()
        self.started_at: float | None = None   # когда начался текущий шаг
        self.step: str = ""                    # что делаем прямо сейчас
        self._proc = None                      # запущенный процесс, чтобы его можно было убить
        self._peak = 0.0                       # пик памяти по всем запускам текущей задачи
        self._tree = None                      # и всё его дерево: обёртка плодит потомков
        # Замок на один рабочий каталог. Планировщик и цикл задач зовут агента
        # через один и тот же Worker, и без него они запускались разом: один читал
        # репозиторий, пока другой его правил, а ручка процесса в Worker одна —
        # второй запуск затирал первую, и /cancel переставал кого-либо убивать.
        # При нескольких исполнителях замок передаётся снаружи: у каждого слота
        # своя папка, а планировщик делит папку со слотом, в котором работает.
        self._agent_lock = lock or asyncio.Lock()
        self._cancelled = False

    def dir_for(self, repo: str) -> Path:
        """Рабочая копия этого исполнителя для этого репозитория.

        Слот в пути обязателен: без него параллельные исполнители переключали бы
        ветки в одной папке и затирали друг друга. Папка привязана к слоту, а не
        к задаче, поэтому клон переиспользуется, а не делается на каждую.
        """
        return self.cfg.workspace / "repos" / repo_slug(repo) / f"w{self.slot}"

    def cancel(self) -> bool:
        """Убивает текущий процесс агента. True, если было что убивать."""
        self._cancelled = True
        proc, tree = self._proc, self._tree
        if proc is None or proc.returncode is not None:
            return False
        if tree is not None:
            if not tree.kill():
                # Подробности уже в журнале; в отчёте задачи об этом скажет handle.
                self.kill_unconfirmed = True
                self._keep_unconfirmed(tree)
            return True
        try:
            proc.kill()
        except ProcessLookupError:
            return False
        return True

    def _keep_unconfirmed(self, tree: ProcessTree) -> None:
        if tree not in self._orphans:
            self._orphans.append(tree)

    @property
    def cleanup_unknown(self) -> bool:
        return bool(self._orphans)

    def clear_orphans(self) -> int:
        """Повторить снятие неподтверждённых деревьев. Сколько осталось неясных.

        Дерево выбывает из списка, только когда остановка подтверждена И ручка
        задания закрыта. Всё остальное остаётся и держит замок на новые запуски.
        """
        still = []
        for tree in self._orphans:
            if tree.kill() and tree.close():
                continue
            still.append(tree)
        self._orphans = still
        return len(still)

    def refuse_if_cleanup_unknown(self) -> None:
        if self._orphans and self.clear_orphans():
            raise CleanupUnknown(CLEANUP_UNKNOWN_MESSAGE)

    def elapsed(self) -> int:
        return 0 if self.started_at is None else int(time.monotonic() - self.started_at)

    async def _run(self, *args: str, cwd: Path | None = None, timeout: int = 300,
                   check: bool = True, stdin: str | None = None,
                   stdout_only: bool = False) -> tuple[int, str]:
        # UTF-8 для дочерних процессов: на Windows по умолчанию cp1252 и кириллица ломается
        env = {**agent_env(), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        if self.cfg.thinking_tokens:
            env["MAX_THINKING_TOKENS"] = self.cfg.thinking_tokens
        if len(args) > 1 and args[0] == "git" and args[1] in GIT_NETWORK:
            # Папки нет и не будет: git не найдёт в ней ни одного хука.
            env |= git_auth_env(self.cfg.github_token, self.cfg.workspace / "no-hooks")
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=str(cwd or self.repo_dir), env=env,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            # для разбора вывода git предупреждения (stderr) в него подмешивать нельзя
            stderr=asyncio.subprocess.DEVNULL if stdout_only else asyncio.subprocess.STDOUT,
            **spawn_kwargs(),
        )
        data = stdin.encode("utf-8") if stdin is not None else None
        # Снимать надо всё дерево: `claude.CMD` поднимает `node.exe`, и убитая обёртка
        # оставляет узел работать — он доедает токены и держит файлы рабочей папки.
        try:
            tree = ProcessTree(proc)
        except RuntimeError:
            # Дерево уже снято; ждём, чтобы не оставить зомби, но не бесконечно.
            try:
                await asyncio.wait_for(proc.wait(), timeout=KILL_WAIT)
            except asyncio.TimeoutError:
                self.kill_unconfirmed = True
                logger.error("Процесс не вышел за %s с после снятия", KILL_WAIT)
            raise
        self._proc, self._tree = proc, tree
        try:
            out, _ = await asyncio.wait_for(proc.communicate(data), timeout=timeout)
        except asyncio.TimeoutError:
            confirmed = tree.kill()
            # Ожидание ограничено: после снятия дерева процесс обязан выйти, а не
            # выйдет — значит, это неизвестность, а не повод висеть вечно.
            try:
                await asyncio.wait_for(proc.wait(), timeout=KILL_WAIT)
            except asyncio.TimeoutError:
                confirmed = False
                logger.error("Процесс не вышел за %s с после снятия дерева", KILL_WAIT)
            if not confirmed:
                self.kill_unconfirmed = True
                self._keep_unconfirmed(tree)
            raise RuntimeError(f"Таймаут {timeout}s: {args[0]}"
                               + ("" if confirmed else
                                  " — остановку всех процессов подтвердить не удалось"))
        finally:
            # Спрашиваем до close(): на Windows пик живёт в задании, а close()
            # отпускает последнюю ручку, и задание уходит вместе с цифрой.
            peak = tree.peak_bytes()
            if peak:
                self._peak = max(self._peak, peak / 1024 / 1024)
            # Неподтверждённое дерево не закрываем: закрытие забрало бы последнюю
            # возможность спросить задание, пусто ли оно. Не закрылась ручка —
            # тоже в список: владение остаётся за нами до подтверждённого закрытия.
            if tree not in self._orphans and not tree.close():
                self._keep_unconfirmed(tree)
                self.kill_unconfirmed = True
            # Снимаем только свою ручку. Чужую обнулять нельзя: закончившийся
            # план обезоружил бы /cancel для работающей задачи.
            if self._proc is proc:
                self._proc, self._tree = None, None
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
        await self.sync_repo(*self.target(task))
        await self._run("git", "checkout", "--force", "-B", task.branch)

    async def sync_repo(self, repo: str, base: str) -> None:
        """Рабочая копия — ровно то, что лежит в ветке base на GitHub."""
        if not (self.repo_dir / ".git").exists():
            self.cfg.workspace.mkdir(parents=True, exist_ok=True)
            await self._run("git", "clone",
                            self.gh.clone_url(self.cfg.github_token, repo),
                            str(self.repo_dir), cwd=self.repo_dir.parent, timeout=600)
        else:
            # Клоны до v46 хранят токен в адресе origin. Убираем до запуска агента.
            _, url = await self._run("git", "config", "--get", "remote.origin.url",
                                     check=False, stdout_only=True)
            clean = re.sub(r"^(https?://)[^/@]*@", r"\1", url.strip())
            if clean != url.strip():
                await self._run("git", "remote", "set-url", "origin", clean)
        await self._run("git", "fetch", "origin", base)
        # Прерванный прогон оставляет рабочую копию грязной, и обычный checkout падает,
        # блокируя все следующие задачи. --force выбрасывает такой мусор.
        await self._run("git", "checkout", "--force", "-B", base, f"origin/{base}")
        await self._run("git", "reset", "--hard", f"origin/{base}")
        # Уборка — гигиена, а не правильность, и падать из-за неё нельзя.
        # Вживую: OneDrive держал открытой одну папку, git clean вернул 1 с
        # warning, подготовка падала — и репозиторий стал неработоспособен
        # навсегда, каждая следующая задача умирала на том же месте. То, что
        # действительно важно, ловит сторож мусора перед push.
        code, out = await self._run("git", "clean", "-fdx", "-e", ".venv",
                                    check=False)
        if code != 0:
            logger.warning("Уборка рабочей копии прошла не полностью:\n%s", out[-500:])

    def sandboxed(self, args: list[str]) -> list[str]:
        return docker_wrap(self.cfg, self.repo_dir, args) if self.cfg.sandbox == "docker" else args

    def looks_like_site(self) -> bool:
        """Статический сайт: html есть, а тестов нет."""
        if (self.repo_dir / "tests").exists():
            return False
        return any(self.repo_dir.glob("**/*.html")) or any(self.repo_dir.glob("*.htm"))

    def check_for(self, repo: str) -> Check | None:
        """Чем проверять. Выбор владельца сильнее автоопределения."""
        chosen = self.chosen_check(repo)
        if chosen:
            return Check("свой", chosen, "задано командой /verify")
        return detect(self.repo_dir)

    async def plan(self, request: str, repo: str) -> tuple[list[planner.Proposal], str]:
        """Разложить просьбу на задачи. Возвращает (задачи, причина отказа).

        Ничего не создаёт и не меняет: только читает репозиторий и предлагает
        список. Создание issue — отдельный шаг, после кнопки владельца.
        """
        self.step = "агент планирует"
        async with self._agent_lock:
            try:
                self.refuse_if_cleanup_unknown()
            except CleanupUnknown as e:
                return [], str(e)
            # Отмена относилась к прошлой задаче. С неснятым флагом план доходил
            # до конца, стоил денег и объявлялся отменённым.
            self._cancelled = False
            # Папка могла остаться от другого проекта: план читал чужой код.
            self.repo_dir = self.dir_for(repo)
            self.repo_dir.parent.mkdir(parents=True, exist_ok=True)
            if base := self.project_base(repo):
                await self.sync_repo(repo, base)
            code, out = await self._run(
                *self.sandboxed(plan_args(self.cfg)),
                stdin=planner.prompt(request, repo),
                timeout=self.cfg.agent_timeout, check=False)
        await self._count_cost(out)
        ok, text = parse_agent_output(out)
        if not ok:
            return [], text or f"Агент вышел с кодом {code}."
        return planner.parse(text)

    async def _count_cost(self, out: str) -> None:
        """Цена плана или ревью — в суточный счёт. Сбой учёта их не отменяет."""
        usd, _ = parse_agent_cost(out)
        if usd:
            try:
                await asyncio.to_thread(self.add_spend, usd)
            except Exception:  # noqa: BLE001
                logger.exception("Не записалась цена плана или ревью: $%.2f", usd)

    async def review(self, task: Task) -> reviewer.Review | None:
        """Второй взгляд на то, что получилось. None — если посмотреть не вышло.

        Запускается после того, как PR открыт: смотреть есть на что, и исправить
        по дороге уже нельзя. Ни на что не влияет — результат ложится рядом с
        кнопкой владельца.
        """
        self.step = "второй взгляд"
        base = f"origin/{task.base_branch}"
        code, diff = await self._run("git", "diff", f"{base}...HEAD", check=False)
        if code != 0 or not diff.strip():
            logger.warning("Ревью не состоялось: не получен diff от %s (код %s)", base, code)
            return None
        changed = [name for _status, name in await self.changed_files(base)]
        async with self._agent_lock:
            try:
                self.refuse_if_cleanup_unknown()
            except CleanupUnknown:
                logger.warning("Ревью не состоялось: остановку прошлого агента не подтвердили")
                return None
            code, out = await self._run(
                *self.sandboxed(review_args(self.cfg)),
                stdin=reviewer.prompt(task.title, task.body or "", changed,
                                      diff[:DIFF_LIMIT]),
                timeout=self.cfg.agent_timeout, check=False)
        await self._count_cost(out)
        ok, text = parse_agent_output(out)
        if not ok:
            logger.warning("Ревью не состоялось: агент вышел с кодом %s", code)
            return None
        return reviewer.parse(text)

    async def design_review(self, task: Task, repo: str, res: "Result",
                            allowed: "list[str] | None" = None) -> None:
        """Один проход самокритики: агент смотрит собственные снимки и правит
        самое заметное. Правки остаются, только если проверки после них всё ещё
        зелёные; иначе возвращаем дерево как было. Сбой отзыва — не сбой задачи."""
        if not self.cfg.design_review or self.cfg.sandbox == "docker":
            return  # в контейнере снимков не видно: папка снаружи не смонтирована
        if self.shots_dir is None:
            return
        tree = ""
        try:
            await self._run("git", "add", "-A")
            _, tree = await self._run("git", "write-tree", stdout_only=True)
            tree = tree.strip()
            self.step = "агент смотрит свой дизайн"
            res.log.append("Самокритика дизайна")
            args = agent_args(self.cfg, self.check_for(repo))
            args[args.index("--max-turns") + 1] = str(self.cfg.design_review_turns)
            args += ["--add-dir", str(self.shots_dir)]
            repair = res.tests_passed is False
            findings = res.tests_output[-1500:] if repair else ""
            mode = design.effective_mode(self.cfg.design_review_mode,
                                         f"{task.title}\n{task.body}", repair)
            if allowed is None:
                mode = "FULL_REFINEMENT" if mode == "SCOPED_FIX" else mode
            res.log.append(f"Режим самокритики: {mode}")
            code, out = await self._run(
                *self.sandboxed(args),
                stdin=design.review_prompt(res.shots, findings, mode, allowed or []),
                timeout=self.cfg.agent_timeout, check=False)
            ok, text = parse_agent_output(out)
            cost, _ = parse_agent_cost(out)
            res.cost_usd = (res.cost_usd or 0) + (cost or 0)
            if code != 0 or not ok:
                # Раньше причина пропадала: в логе было пусто, и непонятно, упал ли агент,
                # упёрся в лимит шагов или вернул не тот вывод.
                logger.warning("Самокритика дизайна: код %s, вывод разобран: %s, хвост: %s",
                               code, ok, (out or "")[-600:].replace("\n", " "))
                await self._rollback(tree, res)
                res.warnings.append(
                    f"Самокритика дизайна не состоялась (код {code}), оставлен первый вариант.")
                return
            proposals = design.proposals_of(text)
            _, status = await self._run("git", "status", "--porcelain")
            new_tree = await self._current_tree()
            if not status.strip() or tree == new_tree:
                res.log.append("Агент не нашёл, что править в дизайне")
                self._add_proposals(res, proposals)
                return
            # Границы режима держит код, а не просьба в промпте: агент мог не послушаться.
            touched = await self._tree_files(tree, new_tree)
            outside = touched if mode == "REVIEW_ONLY" else (
                [f for f in touched if f not in set(allowed or [])]
                if mode == "SCOPED_FIX" and allowed is not None else [])
            if outside:
                wanted = text.split("Правки по дизайну:")[-1].strip() \
                    if "Правки по дизайну:" in text else ""
                await self._rollback(tree, res)
                shown = ", ".join(outside[:5]) + (" и др." if len(outside) > 5 else "")
                res.warnings.append(
                    f"Самокритика вышла за границы задачи (режим {mode}, тронуто: {shown}). "
                    "Её правки отменены и ниже даны предложениями: решай сам.")
                self._add_proposals(res, "\n".join(x for x in (proposals, wanted) if x))
                return
            self._add_proposals(res, proposals)
            passed, tests_out, ran = await self.run_tests(repo)
            if passed is not True:
                await self._rollback(tree, res)
                res.warnings.append(
                    "Правки по дизайну не прошли проверки и отменены, оставлен первый "
                    "вариант." if repair else
                    "Правки по дизайну сломали проверки и отменены, оставлен первый вариант.")
                self.step = "гоняю тесты"
                await self.run_tests(repo)  # браузерный итог и снимки — снова от первого варианта
                return
            res.tests_passed, res.tests_output, res.tests_ran = passed, tests_out, ran
            res.browser = self.browser or "unknown"
            if res.browser == "unknown" and BROWSER_UNKNOWN_WARNING not in res.warnings:
                res.warnings.append(BROWSER_UNKNOWN_WARNING)
            res.shots = [str(p) for p in (self.shots_dir / "phone.png",
                                          self.shots_dir / "desktop.png") if p.exists()]
            block = text.split("Правки по дизайну:")[-1].strip() if "Правки по дизайну:" in text \
                else ""
            if block:
                res.summary = (res.summary.rstrip() + "\n\nПравки по дизайну:\n"
                               + block)[:SUMMARY_MAX]
            res.log.append("Исправления проверок приняты" if repair else "Правки по дизайну приняты")
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 — отзыв необязателен
            logger.warning("Самокритика дизайна упала: %s", e)
            # Упасть можно уже после правок агента: возвращаем снимок и проверяем,
            # что вернули, а не верим, что вернули.
            if tree:
                await self._rollback(tree, res)
            res.warnings.append("Самокритика дизайна не состоялась, оставлен первый вариант.")

    @staticmethod
    def _add_proposals(res: "Result", proposals: str) -> None:
        if proposals:
            res.summary = (res.summary.rstrip() + "\n\nПредложения по дизайну (не применены, "
                           "решает владелец):\n" + proposals)[:SUMMARY_MAX]

    async def _tree_files(self, old: str, new: str) -> list[str]:
        """Какие файлы различаются между двумя деревьями."""
        _, raw = await self._run("git", "diff", "--name-only", "--no-renames", "-z", old, new,
                                 stdout_only=True)
        return [x for x in raw.split("\0") if x]

    async def _current_tree(self) -> str:
        await self._run("git", "add", "-A")
        _, tree = await self._run("git", "write-tree", stdout_only=True)
        return tree.strip()

    async def _rollback(self, tree: str, res: "Result") -> bool:
        """Вернуть дерево к снимку и сверить результат с ним.

        Не подтвердился откат (ошибка git или итоговое дерево не равно снимку) —
        в PR может лежать не то, что проверяли. Тогда Merge закрыт, а владельцу
        сказано об этом прямо.
        """
        try:
            await self._restore_tree(tree)
            ok = (await self._current_tree()) == tree
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error("Откат самокритики не удался: %s", e)
            ok = False
        if not ok:
            res.rollback_unconfirmed = True
            res.warnings.append("Откат правок самокритики не подтверждён: код в PR может "
                                "отличаться от проверенного. Merge закрыт — посмотри PR глазами.")
        return ok

    async def _restore_tree(self, tree: str) -> None:
        await self._run("git", "add", "-A")
        await self._run("git", "read-tree", "--reset", "-u", tree)

    async def browser_check(self) -> tuple[int, str]:
        """Сайт в настоящем браузере. Снимки — в папку задачи, если она задана."""
        args = [sys.executable, str(BROWSERCHECK), str(self.repo_dir)]
        if self.shots_dir is not None:
            # Снимки прошлой попытки той же задачи не должны выдать себя за новые.
            for old in ("phone.png", "desktop.png"):
                (self.shots_dir / old).unlink(missing_ok=True)
            args.append(str(self.shots_dir))
        try:
            code, out = await self._run(*args, timeout=180, check=False)
        except Exception as e:  # noqa: BLE001 — таймаут или сбой: не беда сайта
            return BROWSER_NOT_INSTALLED, f"Проверка в браузере не доработала: {e}"
        return code, out

    async def run_tests(self, repo: str = "") -> tuple[bool | None, str, int | None]:
        """Исход, хвост вывода для владельца и число выполненных тестов.

        Число считаем здесь, по полному выводу, и отдаём вместе с исходом. Раньше
        наружу уходил только обрезанный хвост, и вызывающий считал по нему: у
        `go test ./...`, который печатает строку на тест и итога не даёт вовсе,
        сотня тестов превращалась в полтора десятка. Заниженное число хуже
        отсутствующего — на него смотрят, решая, была ли проверка настоящей.
        """
        check = self.check_for(repo)
        if check is None:
            return None, ("Проверку определить не вышло: ни тестов, ни html, ни знакомого "
                          "описания проекта. Задай её командой /verify <команда>."), None
        if check.is_site:
            # у лендинга нет pytest, но «готово» всё равно надо чем-то подтверждать
            form_url = self.form_action(repo)
            form_args = ["--form", form_url] if form_url else ["--no-form"]
            form_args += ["--mode", self.project_mode(repo)]
            if (approved := self.approved_images(repo)):
                form_args += ["--approved", ",".join(sorted(approved))]
            code, out = await self._run(sys.executable, str(WEBCHECK), str(self.repo_dir),
                                        *form_args,
                                        timeout=120, check=False)
            bcode, bout = await self.browser_check()
            out = out.rstrip() + "\n" + bout.strip()
            # Три исхода, а не два (замечание Вовы): подтверждает только код 0.
            # Замечания (1) валят проверку, как и webcheck. Всё остальное — не
            # установлена, не доработала, неожиданный код — это незнание: ручной
            # Merge остаётся, а автопубликация без подтверждения не идёт.
            self.browser = {0: "pass", 1: "fail"}.get(bcode, "unknown")
            return code == 0 and bcode != 1, out[-2000:], None
        test_cmd = normalize_test_cmd(check.cmd, sys.executable)
        if self.cfg.sandbox == "docker":
            # в чистом контейнере сначала ставим зависимости проекта
            cmd = ["sh", "-c", "if [ -f requirements.txt ]; then pip install -q -r requirements.txt; "
                               f"fi; {test_cmd}"]
        else:
            cmd = split_cmd(test_cmd)
        code, out = await self._run(*self.sandboxed(cmd), timeout=600, check=False)
        if code != 0 and tests_failed_to_start(out):
            return None, "Не удалось запустить тесты:\n" + out[-1500:], None
        ran = testcount.count(out)
        if ran is None:
            # Формат незнаком. Пишем хвост в лог: иначе разбираться придётся по
            # памяти владельца, а вывод к тому времени уже затёрт следующей задачей.
            logger.warning("Число тестов не распознано (%d символов вывода). Хвост:\n%s",
                           len(out), out[-400:])
        # Нулевой код возврата при нулевом числе тестов — не проверка, а её
        # отсутствие. Такой прогон зелёным не считается: pytest отдаёт 5, но у
        # других инструментов пустой набор проходит с нулём.
        if code == 0 and ran == 0:
            return False, ("Прогон завершился без единого выполненного теста — "
                           "проверять было нечего.\n\n" + out[-1500:]), 0
        return code == 0, out[-1500:], ran

    async def write_brief(self, task: Task) -> bool:
        """Записать BRIEF.md отдельным коммитом. False — он и так такой."""
        (self.repo_dir / BRIEF_FILE).write_text(brief_text(task), encoding="utf-8")
        await self._run("git", "add", BRIEF_FILE)
        code, _ = await self._run("git", "diff", "--cached", "--quiet", check=False)
        if code == 0:
            return False
        await self._run("git", "-c", "user.name=AI Office",
                        "-c", "user.email=office@ai-office.local",
                        "commit", "-m", f"brief: {task.title} (#{task.issue_number})")
        return True

    def _clean_new_package(self, violation: str, changes) -> bool:
        """v52: новый package.json без пакетов и без скриптов установки — не зависимости.

        Первый же каркас нового проекта создаёт package.json ради `npm test`, и гейт
        видел в этом «зависимости»: Merge блокировался на каждом новом сайте. Новый
        файл без единого пакета ничего не ставит. Изменение существующего, любой
        пакет или preinstall/postinstall — по-прежнему блок.
        """
        if not violation.endswith("— зависимости"):
            return False
        path = violation.rsplit(" — ", 1)[0]
        if path.rsplit("/", 1)[-1] != "package.json":
            return False
        if not any(st.startswith("A") and p.replace("\\", "/") == path for st, p in changes):
            return False
        try:
            text = (self.repo_dir / path).read_text(encoding="utf-8")
        except OSError:
            return False
        return not _package_json_names(text)

    async def _dependency_notes(self, base_sha: str, changes) -> list[str]:
        """Имена новых пакетов: человек должен видеть, что именно просит поставить агент."""
        notes = []
        for status, path in changes:
            name = path.replace("\\", "/").rsplit("/", 1)[-1]
            if status.startswith("D") or not (
                    fnmatch.fnmatch(name, "requirements*.txt") or name == "package.json"):
                continue
            try:
                new = (self.repo_dir / path).read_text(encoding="utf-8", errors="replace")
                old = ""
                if not status.startswith("A"):
                    _, old = await self._run("git", "show", f"{base_sha}:{path}",
                                             stdout_only=True)
            except Exception:  # noqa: BLE001 — подсказка не должна ронять задачу
                continue
            if names := added_dependencies(path, old, new):
                notes.append(f"{path} — новые пакеты, проверь, что они существуют и "
                             f"нужны: {', '.join(names[:8])}")
        return notes

    def _base_eol(self, base_sha: str, path: str) -> str | None:
        """Стиль переводов строк файла в базовом коммите (байты, без перекодировки)."""
        try:
            r = subprocess.run(["git", "show", f"{base_sha}:{path}"], cwd=self.repo_dir,
                               capture_output=True, timeout=30,
                               # без окна консоли на Windows; приостановленный
                               # запуск из spawn_kwargs здесь повесил бы git навсегда
                               creationflags=0x08000000 if os.name == "nt" else 0)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0 or eol.is_binary(r.stdout):
            return None
        return eol.style(r.stdout)

    async def normalize_eol(self, base_sha: str) -> list[str]:
        """Переводы строк в изменениях агента — как в репозитории (см. office.eol).

        До тестов: проверяться должно ровно то, что уйдёт в PR."""
        await self._run("git", "add", "-A")
        changes = await self.changed_files(base_sha)
        paths = [path for st, path in changes if not st.startswith("D")]
        if not paths:
            return []
        _, raw = await self._run("git", "-c", "core.quotepath=off", "ls-files", "--eol",
                                 stdout_only=True)
        base = {path: await asyncio.to_thread(self._base_eol, base_sha, path)
                for st, path in changes if st.startswith("M")}
        return eol.apply(self.repo_dir, eol.plan(paths, base, eol.parse_ls_eol(raw)))

    async def changed_files(self, base_sha: str) -> list[tuple[str, str]]:
        """Всё, что агент изменил относительно базового коммита (в индексе, после git add -A)."""
        _, raw = await self._run("git", "diff", "--cached", "--name-status", "--no-renames",
                                 "-z", base_sha, stdout_only=True)
        return parse_name_status(raw)

    async def handle(self, task: Task) -> Result:
        """Один агент на машине: пока идёт задача, планировщик ждёт, и наоборот.

        Замок стоит на всей работе, а не только на вызове агента: репозиторий
        здесь переключает ветки, а план в это время его читает.

        Пик памяти проставляем здесь, а не внутри: выходов из `_handle` много, и
        на каждом пришлось бы помнить об этом. Провалившаяся задача ест память
        не меньше удачной, так что цифра нужна при любом исходе.
        """
        async with self._agent_lock:
            try:
                self.refuse_if_cleanup_unknown()
            except CleanupUnknown as e:
                return Result(ok=False, error=str(e))
            self.kill_unconfirmed = False
            self.browser = ""
            res = await self._handle(task)
            res.peak_mb = round(self._peak, 1)
            # Память проекта: следующая задача увидит, чем кончилась эта.
            journal.record(self.cfg.workspace, self.target(task)[0], task, res)
            if self.kill_unconfirmed:
                res.warnings.append("Остановку всех процессов агента подтвердить не "
                                    "удалось — проверь диспетчер задач (node.exe).")
            return res

    @property
    def busy(self) -> bool:
        """Агент сейчас занят. Команде лучше отказать, чем встать в очередь молча."""
        return self._agent_lock.locked()

    async def _handle(self, task: Task) -> Result:
        res = Result(ok=False)
        self._cancelled = False
        self._peak = 0.0  # пик считаем за задачу, а не за всю жизнь процесса
        self.started_at = time.monotonic()
        repo, base = self.target(task)
        # у каждого проекта своя папка: клоны не перетирают друг друга
        self.repo_dir = self.dir_for(repo)
        self.repo_dir.parent.mkdir(parents=True, exist_ok=True)
        # Снимки каждой задачи — в свою папку, старые не путаются с новыми.
        self.shots_dir = (self.cfg.workspace / "shots"
                          / f"{repo_slug(repo)}-{task.issue_number}")
        try:
            self.step = "готовлю репозиторий"
            res.log.append("Готовлю репозиторий")
            await self.prepare_repo(task)
            # Бриф пишет система, а не агент, и до него: новый заказчик обязан
            # сменить BRIEF.md, а агенту трогать его нельзя — иначе он подгонит
            # факты под свой код. Раньше это противоречие блокировало Merge
            # каждого нового клиента. Базовый коммит берём ПОСЛЕ записи брифа:
            # гейт меряет агента от него, и правка брифа агентом всё ещё видна.
            if is_brief(task) and self.looks_like_site():
                if await self.write_brief(task):
                    res.log.append("Бриф записан со слов владельца")
            _, base_sha = await self._run("git", "rev-parse", "HEAD", stdout_only=True)
            base_sha = base_sha.strip()

            self.step = "агент пишет код"
            res.log.append("Агент работает")
            # Чем проверяет система — тем же агент может проверить себя до сдачи.
            run_check = self.check_for(repo)
            if run_check is None and is_empty_repo(self.repo_dir):
                run_check = BOOTSTRAP_CHECK  # v52: каркас нового проекта может проверить себя
            code, out = await self._run(*self.sandboxed(agent_args(self.cfg, run_check)),
                                        # Раскладку тестов берём из распознавания, а
                                        # не из check_for: команда, заданная через
                                        # /verify, говорит, ЧТО запускать, и ничего
                                        # не говорит о том, ГДЕ у проекта тесты.
                                        stdin=build_prompt(task, self.looks_like_site(),
                                                           detect(self.repo_dir),
                                                           self.form_action(repo),
                                                           self.project_mode(repo),
                                                           journal.memory_block(
                                                               self.cfg.workspace, repo),
                                                           run_check=run_check),
                                        timeout=self.cfg.agent_timeout, check=False)
            agent_ok, res.summary = parse_agent_output(out)
            res.checklist, res.unmet = parse_acceptance(res.summary)
            res.cost_usd, res.turns = parse_agent_cost(out)
            if code != 0 or not agent_ok:
                res.error = f"Агент завершился с ошибкой:\n{res.summary or out[-800:]}"
                return res

            _, status = await self._run("git", "status", "--porcelain")
            if not status.strip():
                res.nothing_to_do = True
                said = " ".join((res.summary or "").split())
                res.error = "Агент ничего не изменил."
                if said:
                    res.error += " Его ответ: " + (said[:600] + ("…" if len(said) > 600 else ""))
                return res

            try:
                if fixed := await self.normalize_eol(base_sha):
                    res.log.append("Переводы строк приведены к стилю репозитория: "
                                   + ", ".join(fixed[:10]))
            except Exception:  # noqa: BLE001 — косметика не должна ронять задачу
                logger.warning("Переводы строк не выровнены", exc_info=True)

            self.step = "гоняю тесты"
            res.log.append("Запускаю тесты")
            res.tests_passed, res.tests_output, res.tests_ran = await self.run_tests(repo)
            found = self.check_for(repo)
            res.site_check = bool(found and found.is_site)
            if res.tests_count_unknown:
                res.warnings.append("Число выполненных тестов не распознано: код возврата "
                                    "нулевой, но сколько тестов прошло, неизвестно. "
                                    "Автомерж выключен, решает владелец.")
            if res.site_check:
                res.browser = self.browser or "unknown"
                if res.browser == "unknown":
                    res.warnings.append(BROWSER_UNKNOWN_WARNING)
            if res.site_check and self.shots_dir is not None:
                res.shots = [str(p) for p in (self.shots_dir / "phone.png",
                                              self.shots_dir / "desktop.png") if p.exists()]

            if res.site_check and res.tests_passed is not None and res.shots:
                await self._run("git", "add", "-A")
                allowed = [path for _, path in await self.changed_files(base_sha)]
                await self.design_review(task, repo, res, allowed=allowed)

            await self._run("git", "add", "-A")
            changes = await self.changed_files(base_sha)

            # Досмотр до коммита: отправленный в публичный репозиторий ключ уже не вернуть
            if leaks := scan_secrets(self.repo_dir, changes):
                await self._run("git", "reset", "HEAD", "--", ".", check=False)
                res.error = ("🚨 Ничего не отправил: в изменениях нашлось то, "
                             "чего в репозитории быть не должно.\n"
                             + "\n".join(f"- {x}" for x in leaks[:10]))
                return res

            res.gate_touched = [v for v in gate_violations(changes)
                                if not self._clean_new_package(v, changes)]
            res.gate_touched += scale_violations(changes)
            res.gate_touched += await self._dependency_notes(base_sha, changes)
            # Дописываем, а не присваиваем: предупреждения о браузере и об
            # остановке процессов уже лежат здесь, и присваивание их стирало.
            res.warnings += self_edit_warnings(changes)
            await self._run("git", "-c", "user.name=AI Office Agent",
                            "-c", "user.email=agent@ai-office.local",
                            "commit", "-m", f"agent: {task.title} (#{task.issue_number})")
            _, sha = await self._run("git", "rev-parse", "HEAD", stdout_only=True)
            res.head_sha = sha.strip()
            await self._run("git", "push", "--force", "-u", "origin", task.branch, timeout=300)

            # Вес проверки рядом с её исходом: зелёная галочка над одним
            # тривиальным тестом выглядит так же, как над тремя сотнями.
            tests_line = testcount.check_line(res.tests_passed, res.tests_ran,
                                              res.tests_output, res.site_check)
            if res.tests_passed is not True and res.tests_output:
                tests_line += "\n\n```\n" + res.tests_output[-2000:] + "\n```"
            self.step = "открываю PR"
            notes = [tests_line, f"коммит `{res.head_sha[:7]}`"]
            if res.gate_touched:
                notes.append("🔒 агент тронул проверки, Merge из Telegram заблокирован:\n"
                             + "\n".join(f"- {x}" for x in res.gate_touched))
            if res.unmet:
                notes.append("📋 агент сам отметил незакрытые пункты задачи, "
                             "Merge из Telegram заблокирован:\n"
                             + "\n".join(f"- {x}" for x in res.unmet))
            elif not res.checklist:
                notes.append("📋 агент не отчитался по пунктам задачи — "
                             "полнота не подтверждена, Merge из Telegram заблокирован")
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
