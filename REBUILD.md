# AI Office 2.0: план пересборки

Цель: Telegram → GitHub Issue → агент пишет код → тесты → PR → Merge с телефона.
Один сильный агент (Claude Code в headless-режиме) вместо 7 ролей на бесплатных моделях.

## Этап 0: восстановление ✅
- [x] Убраны из git локальные данные: `ai_office.db`, `chroma_db/`, `*.json`, `__pycache__`
- [x] Удалён битый `requirements.md`

## Этап 1: новое ядро `office/` ✅
- [x] `office/bot.py`: Telegram-пульт, отвечает только владельцу (`/task`, `/queue`, кнопки Merge/Закрыть)
- [x] `office/worker.py`: клон → ветка `agent/issue-N` → `claude -p` → тесты → commit → push → PR
- [x] `office/github.py`: issues, PR, merge, close
- [x] Агент не имеет доступа к git push и токену, это делает воркер
- [x] `CLAUDE.md`: правила для агента
- [x] `tests/`: 15 тестов, включая сквозной прогон воркера на локальном git
- [x] GitHub Actions CI: pytest на каждый PR
- [x] `python-telegram-bot` обновлён до 22.x (21.3 не работает на Python 3.13+)
- [x] Старые зависимости вынесены в `requirements-legacy.txt`

## Этап 2: первый живой запуск ← ты здесь
- [ ] Заполнить `.env` (см. `.env.example`)
- [ ] Установить Claude Code и залогиниться
- [ ] `python -m office` → `/task` в Telegram → получить первый PR

## Этап 3: чистка legacy
- [ ] Удалить `agents/`, `bot/`, `core/`, `main.py`, `agent_server.py`, `config.py`, `requirements-legacy.txt`
- [ ] Перенести полезное из `bot/docker_sandbox.py` в запуск агента внутри Docker

## Этап 4: продукт и деплой
- [ ] Выбрать продукт, который AI Office будет строить
- [ ] VPS 24/7 (бот + Claude Code), Railway/Render не подходят для долгих задач агента
