"""PreToolUse-хук: обрезает шумные команды до того, как их вывод попадёт в контекст агента.

Чтение лога на десять тысяч строк стоит десятки тысяч токенов, а полезного в нём —
последние строк тридцать. Хук переписывает саму команду, дописывая срез вывода,
поэтому агенту не нужно ничего знать и ничего соблюдать.

Подключается в .claude/settings.json репозитория:

    {"hooks": {"PreToolUse": [{"matcher": "Bash",
      "hooks": [{"type": "command", "command": "python hooks/trim_output.py"}]}]}}

Python выбран вместо shell-скрипта, потому что на Windows bash есть не всегда.
"""
import json
import re
import sys

# Команды, которые много печатают и почти всегда интересны только концом вывода.
NOISY = (
    r"pytest", r"python -m pytest", r"npm (test|run build|ci|install)",
    r"yarn (test|build)", r"pnpm (test|build)", r"go test", r"cargo (test|build)",
    r"pip install", r"docker build", r"make\b",
)
TAIL_LINES = 80
# Команды, где хвост бесполезен: их не трогаем
SKIP = (r"^git (status|diff|log|show)", r"^ls\b", r"^cat\b", r"^echo\b")


def is_noisy(cmd: str) -> bool:
    c = cmd.strip()
    if any(re.search(p, c) for p in SKIP):
        return False
    if "|" in c or ">" in c:
        return False  # агент уже сам распорядился выводом
    return any(re.search(p, c) for p in NOISY)


def trim(cmd: str, lines: int = TAIL_LINES) -> str:
    return f"{cmd} 2>&1 | tail -n {lines}"


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        print("{}")
        return 0
    cmd = (data.get("tool_input") or {}).get("command", "")
    if not isinstance(cmd, str) or not is_noisy(cmd):
        print("{}")
        return 0
    patched = {**data["tool_input"], "command": trim(cmd)}
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "updatedInput": patched}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
