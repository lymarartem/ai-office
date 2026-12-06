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
python -m pytest -q tests                  # должно быть 15 passed
python -m office
```

Дальше в Telegram: `/task Добавь команду /ping, которая отвечает pong`.

## Команды бота
| Команда | Что делает |
|---|---|
| `/task <заголовок>` + описание с новой строки | создать задачу |
| `/queue` | что сейчас в работе |
| кнопки ✅ Merge / ✖️ Закрыть | решение по PR |

Правила для агента в `CLAUDE.md`, план в `REBUILD.md`.
Папки `agents/`, `bot/`, `core/` и `main.py` — старая версия, будут удалены.
