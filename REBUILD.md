# AI Office 2.0: план пересборки

Цель: Telegram → GitHub Issue → агент пишет код в Docker → PR → approve с телефона.
Один сильный агент (Claude Code / Codex в headless-режиме) вместо 7 ролей на бесплатных моделях.

## Этап 0: восстановление (ветка `rebuild`) ✅
- [x] Убраны из git локальные данные: `ai_office.db`, `chroma_db/`, `*.json`, `__pycache__`
- [x] Удалён битый `requirements.md` (дубль зависимостей в одну строку)
- [x] В `requirements.txt` добавлены недостающие `aiosqlite`, `playwright`
- [ ] Локально: venv, `pip install -r requirements.txt`, проверить запуск `python main.py`

## Этап 1: чистка
Оставляем (это рабочее ядро):
- `bot/handlers.py`: Telegram-пульт (разбить на модули, сейчас 1000+ строк)
- `bot/approval.py`, `bot/permissions.py`: подтверждение действий
- `bot/github_issues.py`, `bot/git_manager.py`
- `bot/docker_sandbox.py`, `bot/task_queue.py`, `bot/rate_limiter.py`

Убираем:
- ролевых агентов: `agents/ceo.py`, `marketing.py`, `designer.py`, `analyst.py`
- `bot/caveman.py`, `bot/distributed.py`, `bot/file_graph.py`
- ChromaDB / векторную память (память = Git + Issues)

## Этап 2: новый мозг
- Один исполнитель: `claude -p` (headless) внутри Docker-контейнера
- Правила для агента в `CLAUDE.md`, ограничения в `.claude/settings.json`
- Цикл: issue → ветка → код → тесты → PR

## Этап 3: контроль качества
- GitHub Actions: pytest на каждый PR
- Ревью вторым проходом агента, финальный merge — только человек

## Этап 4: продукт
- Выбрать реальный продукт, который AI Office будет строить
