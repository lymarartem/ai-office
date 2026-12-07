"""Настройки AI Office 2.0. Всё читается из .env, без обязательных ключей при импорте."""
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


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
    agent_cmd: str = field(default_factory=lambda: os.getenv("AGENT_CMD", "claude"))
    # Модель агента. Sonnet справляется с большинством задач и заметно дешевле Opus.
    # Пусто = решает сам Claude Code по своим настройкам.
    agent_model: str = field(default_factory=lambda: os.getenv("AGENT_MODEL", "sonnet").strip())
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
