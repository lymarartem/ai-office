"""v44: агент сам прогоняет тесты проекта до сдачи.

Живой повод: agency-site, PR #22–25 и #28 пришли красными. Ошибки (тест ищет
цифры в разметке вместе с <h2>, лишний символ в регулярке) один прогон
`npm test` показал бы сразу, но агенту был разрешён только pytest, а правила
сайта о тестах не говорили ничего.
"""
from office.config import Settings
from office.verify import Check
from office.worker import (ALLOWED_TOOLS, TEST_TOOLS, Task, agent_args, agent_tools,
                           build_prompt, can_self_test, code_rules, self_test_rule)

NPM = Check("npm", "npm test", "в package.json есть скрипт test")
SITE = Check("site", "", "html без тестов")
CUSTOM = Check("свой", "make check", "задано командой /verify")


def allowed(args: list[str]) -> list[str]:
    return args[args.index("--allowedTools") + 1].split(",")


def test_npm_project_lets_the_agent_run_npm_test():
    tools = allowed(agent_args(Settings(agent_cmd="claude"), NPM))
    assert "Bash(npm test)" in tools
    assert "Bash(node --test:*)" in tools


def test_without_a_check_tools_are_unchanged():
    assert allowed(agent_args(Settings(agent_cmd="claude"))) == ALLOWED_TOOLS
    assert agent_tools(SITE) == ALLOWED_TOOLS
    assert agent_tools(CUSTOM) == ALLOWED_TOOLS  # чужую команду /verify агенту не открываем


def test_test_tools_are_only_test_commands():
    """Ни установки пакетов, ни произвольного npm run, ни push."""
    for tools in TEST_TOOLS.values():
        for t in tools:
            assert "install" not in t and "npm run" not in t and "push" not in t, t
            assert t not in ("Bash", "Bash(*)", "Bash(npm:*)", "Bash(node:*)"), t


def test_can_self_test():
    assert can_self_test(NPM)
    assert can_self_test(Check("pytest", "python -m pytest -q", ""))
    assert not can_self_test(None)
    assert not can_self_test(SITE)
    assert not can_self_test(CUSTOM)


def test_site_with_npm_tests_is_told_to_run_them():
    """agency-site: правила сайта, но тесты npm есть — агент обязан их прогнать."""
    text = build_prompt(Task(27, "Портфолио"), site=True, check=NPM, run_check=NPM)
    assert "ПЕРЕД СДАЧЕЙ прогони тесты: `npm test`" in text
    assert "ТЕСТЫ:" in text
    # правило стоит до приёмки и до запрета коммитить
    assert text.index("ПЕРЕД СДАЧЕЙ") < text.index("Не делай git commit")


def test_own_new_test_may_be_fixed_existing_may_not():
    rule = self_test_rule(NPM)
    assert "сам написал" in rule and "чини тест" in rule
    assert "Чужие существующие тесты" in rule and "не меняй" in rule


def test_no_self_test_rule_when_agent_cannot_run():
    assert self_test_rule(None) == ""
    assert self_test_rule(SITE) == ""
    text = build_prompt(Task(1, "Лендинг"), site=True, check=SITE, run_check=SITE)
    assert "ПЕРЕД СДАЧЕЙ" not in text


def test_code_rule_4_matches_what_the_agent_can_do():
    assert "Тесты прогоняешь сам" in code_rules(NPM, NPM)
    assert "Запускать тесты тебе не нужно" in code_rules(None)
    # раскладка npm, но проверка своя (/verify) — агенту её не прогнать
    assert "Запускать тесты тебе не нужно" in code_rules(NPM, CUSTOM)


def test_old_callers_without_run_check_get_no_rule():
    """build_prompt без run_check ведёт себя как в v43."""
    text = build_prompt(Task(1, "x"), site=False, check=NPM)
    assert "ПЕРЕД СДАЧЕЙ" not in text


# --- v44: модели по ролям ------------------------------------------------------

from office.worker import plan_args, review_args  # noqa: E402


def model_of(args: list[str]) -> str | None:
    return args[args.index("--model") + 1] if "--model" in args else None


def test_roles_default_to_agent_model():
    cfg = Settings(agent_cmd="claude", agent_model="sonnet")
    assert model_of(plan_args(cfg)) == "sonnet"
    assert model_of(review_args(cfg)) == "sonnet"


def test_reader_roles_can_use_a_cheaper_model():
    cfg = Settings(agent_cmd="claude", agent_model="sonnet",
                   plan_model="haiku", review_model="haiku")
    assert model_of(plan_args(cfg)) == "haiku"
    assert model_of(review_args(cfg)) == "haiku"
    assert model_of(agent_args(cfg)) == "sonnet"  # код пишет основная модель


def test_roles_read_from_env(monkeypatch):
    monkeypatch.setenv("PLAN_MODEL", "haiku")
    cfg = Settings()
    assert cfg.plan_model == "haiku" and cfg.review_model == ""


# --- v45: второй шелл на Windows ----------------------------------------------

def test_npm_tests_are_allowed_in_powershell_too():
    """Задача #29: на v44 агент упёрся в PowerShell — Bash-правило на него не действует."""
    tools = agent_tools(NPM)
    for cmd in ("npm test", "npm test:*", "node --test:*"):
        assert f"Bash({cmd})" in tools and f"PowerShell({cmd})" in tools


def test_powershell_rules_are_only_test_commands_too():
    for tools in TEST_TOOLS.values():
        for t in tools:
            assert t.startswith(("Bash(", "PowerShell(")), t
            assert "install" not in t and "run " not in t and "*)" not in t.replace(":*)", ""), t


def test_rule_says_bare_command_no_cd():
    rule = self_test_rule(NPM)
    assert "без cd" in rule and "Bash" in rule and "PowerShell" in rule
