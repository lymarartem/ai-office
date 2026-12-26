"""Настройки AI Office 2.0. Всё читается из .env, без обязательных ключей при импорте."""
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


# Папки, которые чужой процесс синхронизирует у нас под руками. Рабочая копия
# внутри такой папки — причина, по которой `git clean` возвращает ошибку, а
# запись может встать на минуты: клиент держит открытым каталог, который мы в
# этот момент перезаписываем. Эта же связка — главный подозреваемый по
# зависанию 7 декабря. Имя ищем по частям пути, а не по подстроке: «mydropbox»
# и «project-onedrive-notes» синхронизацией не управляют. А вот «OneDrive -
# Contoso» и «OneDrive-Personal» — настоящие корни клиента, поэтому имя с
# приставкой через пробел или дефис считаем своим. Лишнее предупреждение стоит
# одной строки в /health, пропущенное — вечера на поиск причины.
CLOUD_FOLDERS = ("onedrive", "dropbox", "google drive", "googledrive",
                 "yandexdisk", "yandex.disk", "icloud drive", "mobile documents",
                 "creative cloud files", "mega", "pcloudrive")


def cloud_folder(path: Path) -> str:
    """Имя синхронизирующего сервиса, если путь лежит внутри его папки, иначе ''."""
    # Разметку пути берём как есть: Path на Linux не делит C:\\...\\OneDrive\\x,
    # а проверять windows-путь нам надо именно на Linux, в тестах.
    parts = path.parts if hasattr(path, "parts") else Path(path).parts
    for part in parts:
        bare = part.lower().lstrip("._")
        for name in CLOUD_FOLDERS:
            if bare == name or bare.startswith(name + " ") or bare.startswith(name + "-"):
                return part
    return ""


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    telegram_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", ""))
    owner_id: int = field(default_factory=lambda: _int("OWNER_TELEGRAM_ID", 0))
    github_token: str = field(default_factory=lambda: os.getenv("GITHUB_TOKEN", ""))
    github_repo: str = field(default_factory=lambda: os.getenv("GITHUB_REPO", ""))  # owner/repo
    base_branch: str = field(default_factory=lambda: os.getenv("BASE_BRANCH", "main"))
    workspace: Path = field(
        default_factory=lambda: Path(os.getenv("WORKSPACE_DIR", str(BASE_DIR / "workspace")))
    )
    # Сколько задач агент ведёт одновременно. Единица — прежнее поведение: одна
    # задача, один агент. Больше имеет смысл, только если хватает памяти: пик
    # одного прогона видно в /stats, и три таких должны влезть с запасом.
    parallel: int = field(
        default_factory=lambda: max(1, min(8, int(os.getenv("AGENT_PARALLEL", "1") or 1))))

    # Второй взгляд на готовый PR от агента, который его не писал. Стоит
    # отдельного прогона на каждую задачу, поэтому по умолчанию выключен:
    # включать стоит по цифре — сколько раз он нашёл то, чего не нашёл гейт.
    review_pr: bool = field(
        default_factory=lambda: os.getenv("REVIEW_PR", "").strip().lower()
        in ("1", "true", "yes", "да"))

    # Суточный потолок расходов агента в долларах. 0 — без потолка. Бот, который
    # берёт задачи сам и круглосуточно, без этого превращается в счётчик: узнаёшь
    # о сумме из выписки, а не от него.
    daily_limit_usd: float = field(
        default_factory=lambda: float(os.getenv("DAILY_LIMIT_USD", "0") or 0))
    # Сколько памяти должно быть свободно, чтобы взять задачу, в мегабайтах.
    # Пик одного прогона на ноутбуке — 1,3 ГБ; 0 — не проверять.
    min_free_ram_mb: int = field(default_factory=lambda: _int("MIN_FREE_RAM_MB", 1500))
    # Один проход самокритики сайта по собственным снимкам: лишний вызов агента,
    # зато самый заметный скачок качества. 0 — выключить.
    design_review: bool = field(
        default_factory=lambda: os.getenv("DESIGN_REVIEW", "1").strip().lower()
        not in ("0", "false", "no", "off"))
    design_review_turns: int = field(default_factory=lambda: _int("DESIGN_REVIEW_TURNS", 8))
    # Что самокритике можно: REVIEW_ONLY — только замечания, SCOPED_FIX — правки лишь
    # в файлах самой задачи, FULL_REFINEMENT — вся доработка. Включает владелец в .env.
    design_review_mode: str = field(
        default_factory=lambda: (os.getenv("DESIGN_REVIEW_MODE", "SCOPED_FIX").strip().upper()
                                 if os.getenv("DESIGN_REVIEW_MODE", "SCOPED_FIX").strip().upper()
                                 in ("REVIEW_ONLY", "SCOPED_FIX", "FULL_REFINEMENT")
                                 else "SCOPED_FIX"))
    agent_cmd: str = field(default_factory=lambda: os.getenv("AGENT_CMD", "claude"))
    # Модель агента. Sonnet справляется с большинством задач и заметно дешевле Opus.
    # Пусто = решает сам Claude Code по своим настройкам.
    agent_model: str = field(default_factory=lambda: os.getenv("AGENT_MODEL", "sonnet").strip())
    # Планировщик и ревью только читают: им часто хватает модели попроще (haiku).
    # Пусто = та же модель, что AGENT_MODEL, то есть поведение как в v43.
    plan_model: str = field(default_factory=lambda: os.getenv("PLAN_MODEL", "").strip())
    review_model: str = field(default_factory=lambda: os.getenv("REVIEW_MODEL", "").strip())
    # Потолок размышлений для моделей с фиксированным бюджетом. Пусто = не трогаем.
    thinking_tokens: str = field(default_factory=lambda: os.getenv("MAX_THINKING_TOKENS", "").strip())
    agent_timeout: int = field(default_factory=lambda: _int("AGENT_TIMEOUT_SEC", 1800))
    agent_max_turns: int = field(default_factory=lambda: _int("AGENT_MAX_TURNS", 20))
    # По умолчанию тестами гоняем тот же Python, что запустил бота: в клоне репозитория
    # своего venv нет, а системный python обычно без pytest и зависимостей.
    test_cmd: str = field(
        default_factory=lambda: os.getenv("TEST_CMD", "") or f'"{sys.executable}" -m pytest -q')
    # none = агент на хосте; docker = агент и тесты в контейнере (см. Dockerfile.agent)
    sandbox: str = field(default_factory=lambda: os.getenv("AGENT_SANDBOX", "none").lower())
    docker_image: str = field(default_factory=lambda: os.getenv("AGENT_IMAGE", "ai-office-agent"))
    docker_auth_volume: str = field(
        default_factory=lambda: os.getenv("AGENT_AUTH_VOLUME", "ai-office-claude"))

    def missing(self) -> list[str]:
        """Какие обязательные переменные не заданы."""
        need = {
            "TELEGRAM_BOT_TOKEN": self.telegram_token,
            "OWNER_TELEGRAM_ID": self.owner_id,
            "GITHUB_TOKEN": self.github_token,
            "GITHUB_REPO": self.github_repo,
        }
        bad = [k for k, v in need.items() if not v]
        if self.sandbox not in ("none", "docker"):
            bad.append("AGENT_SANDBOX (none или docker)")
        return bad


def load() -> Settings:
    return Settings()
