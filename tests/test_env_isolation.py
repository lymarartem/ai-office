"""Тесты не зависят от .env того, кто их запускает."""
import os

from office.config import Settings
from conftest import OWNER_ENV


def test_owner_settings_are_cleared_before_each_test():
    leaked = [name for name in OWNER_ENV if name in os.environ]
    assert not leaked, f"в тест протекли настройки из .env: {leaked}"


def test_default_branch_is_main_whatever_the_owner_uses(tmp_path):
    assert Settings(workspace=tmp_path / "ws").base_branch == "main"
