"""Общие предохранители прогона.

Тесты не должны трогать боевое состояние. Два теста строили Settings() со
значениями по умолчанию и тем самым открывали рабочую базу и дописывали
рабочий журнал прямо в дереве проекта: на машине владельца это та же база, с
которой в этот момент работает бот. Нашлось это не тестом, а при сборке
архива — мусор из workspace уезжал бы получателю вместе с кодом.
"""
import shutil
from pathlib import Path

import pytest

from office import offthread

WORKSPACE = Path(__file__).resolve().parent.parent / "workspace"


@pytest.fixture(autouse=True)
def production_workspace_stays_untouched(request):
    """Любой тест, создавший боевой workspace, валит сам себя.

    Чистим за собой, иначе первая же поломка потянет за собой все следующие
    тесты и настоящую причину будет не видно.
    """
    existed = WORKSPACE.exists()
    yield
    if WORKSPACE.exists() and not existed:
        shutil.rmtree(WORKSPACE, ignore_errors=True)
        pytest.fail(
            f"{request.node.name} создал боевой workspace в дереве проекта. "
            "Передай Settings(workspace=tmp_path / 'ws') или подмени WORKSPACE_DIR.")


@pytest.fixture(autouse=True)
def abandoned_steps_do_not_leak_between_tests():
    """Счётчик брошенных шагов — состояние процесса, а не теста.

    Тесты нарочно роняют шаги по потолку, и их потоки живут ещё секунды. Без
    сброса третий такой тест упирается в порог STALLED_MAX, и падает уже
    соседний тест, к потолкам отношения не имеющий.
    """
    offthread._abandoned = 0
    yield
    offthread._abandoned = 0


@pytest.fixture(autouse=True)
def design_review_is_off_unless_a_test_turns_it_on(monkeypatch):
    """Самокритика дизайна — второй вызов агента; тесты, считающие вызовы и
    запросы агента, не должны его видеть. Тесты самой самокритики включают её
    сами: monkeypatch.setenv("DESIGN_REVIEW", "1")."""
    monkeypatch.setenv("DESIGN_REVIEW", "0")


# Настройки владельца из .env. office.config при импорте кладёт .env в окружение,
# и без этой чистки тесты видят личные значения запускающего: 16 декабря на ноуте
# BASE_BRANCH=rebuild уронил 7 тестов, которые в чистой среде проходят. Тесты
# обязаны давать один результат на любой машине, поэтому окружение обнуляем.
OWNER_ENV = (
    "TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID", "GITHUB_REPO", "GITHUB_TOKEN",
    "BASE_BRANCH", "AGENT_CMD", "AGENT_MODEL", "PLAN_MODEL", "REVIEW_MODEL", "AGENT_TIMEOUT_SEC", "AGENT_MAX_TURNS",
    "TEST_CMD", "AGENT_SANDBOX", "WORKSPACE_DIR", "DAILY_LIMIT_USD",
    "DESIGN_REVIEW_TURNS", "DESIGN_REVIEW_MODE", "AGENT_PARALLEL", "MIN_FREE_RAM_MB",
    "STRICT_ISOLATION", "REVIEW_PR", "AGENT_IMAGE", "AGENT_AUTH_VOLUME",
    "ANTHROPIC_API_KEY", "MAX_THINKING_TOKENS",
)


@pytest.fixture(autouse=True)
def owner_env_does_not_leak_into_tests(monkeypatch):
    """Каждый тест стартует без настроек из .env; нужное тест ставит сам."""
    for name in OWNER_ENV:
        monkeypatch.delenv(name, raising=False)
