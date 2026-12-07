# AI Office 2.0

Пишешь задачу в Telegram, агент делает её в отдельной ветке и присылает PR с кнопкой Merge.

```
/task  →  GitHub Issue  →  Claude Code (ветка agent/issue-N)  →  pytest  →  PR  →  ✅ Merge
```

## Запуск (Windows, PowerShell)

```powershell
cd $HOME\OneDrive\Desktop\ai-office
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

npm install -g @anthropic-ai/claude-code   # нужен Node.js
claude                                     # один раз войти через подписку, потом /exit

copy .env.example .env                     # заполнить токены
python -m pytest -q tests                  # должно быть 65 passed
python -m office
```

Дальше в Telegram: `/task Добавь команду /ping, которая отвечает pong`.

## Команды бота
| Команда | Что делает |
|---|---|
| `/task <заголовок>` + описание с новой строки | создать задачу |
| `/queue` | что сейчас в работе |
| кнопки ✅ Merge / ✖️ Закрыть | решение по PR |

## Безопасность
- Бот отвечает только `OWNER_TELEGRAM_ID`, остальным «Нет доступа».
- Агент не может делать `git push` и не видит токен GitHub: коммит и PR делает воркер.
- Кнопка Merge появляется только при зелёных тестах. Если тесты упали или их нет, PR проверяешь и мёржишь вручную на GitHub.
- Агент не должен править то, чем его проверяют. Новые тесты ему можно (`tests/test_*.py`), а менять или удалять существующие тесты, `conftest.py`, настройки pytest, CI, `requirements*.txt` и `CLAUDE.md` нельзя. Если он это сделал, Merge блокируется, а в Telegram и в теле PR написано, что именно тронуто. Это не защита от всего (код может обмануть тесты и косвенно), а способ не пропустить самую простую подмену.
- Merge привязан к проверенному коммиту: бот запоминает sha, на котором прошли тесты, и просит GitHub смёржить именно его. Если после этого в ветку попал новый коммит, GitHub отвечает 409 и мёржа не будет.
- Правки кода самого бота (`office/`) Merge не блокируют, но в сообщении стоит предупреждение: так бот может развивать себя.
- После перезапуска бот сам возвращает в очередь открытые issues с меткой `agent`, у которых ещё нет PR.

## Песочница (Docker)
По умолчанию `AGENT_SANDBOX=none`: агент и тесты работают прямо на компьютере. Бот предупреждает об этом при старте.
Чтобы изолировать агента, поставь Docker Desktop и выполни:

```powershell
docker build -f Dockerfile.agent -t ai-office-agent .
docker run -it --rm -v ai-office-claude:/home/agent/.claude -e CLAUDE_CONFIG_DIR=/home/agent/.claude ai-office-agent claude
```
Во втором шаге войди в Claude и набери `/exit`. Потом пропиши в `.env` `AGENT_SANDBOX=docker`.
Контейнер видит только папку репозитория, работает без root и с лимитами по памяти, CPU и процессам. Сеть оставлена: она нужна для API Claude.

Правила для агента в `CLAUDE.md`, план в `REBUILD.md`.
Папки `agents/`, `bot/`, `core/` и `main.py` — старая версия, будут удалены.
