# Убирает из репозитория прошлую жизнь проекта: шесть агентов на OpenRouter,
# их сервер и деплой на Render. Живой код на них не ссылается — проверено
# поиском по office/, tests/ и tools/.
#
# Удаляет через git, а не мимо него: всё остаётся в истории и возвращается
# одной командой `git checkout HEAD~1 -- <путь>`. Незакоммиченные изменения
# скрипт не тронет — при их наличии он остановится и скажет.
#
# Dockerfile.agent намеренно оставлен: он относится к изоляции агента, которой
# ещё не было, а не к тому, что мы выбрасываем.

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

if (-not (Test-Path ".git")) { throw "Это не корень репозитория." }

$dirty = git status --porcelain
if ($dirty) {
    Write-Host "В рабочей копии есть несохранённые изменения:" -ForegroundColor Yellow
    Write-Host $dirty
    throw "Сначала закоммить или отложи их — иначе удаление смешается с твоей правкой."
}

$legacy = @("agents", "bot", "core", "main.py", "agent_server.py", "config.py",
            "Procfile", "render.yaml", "runtime.txt", "requirements-legacy.txt",
            "update.bundle", "update2.bundle")

$found = $legacy | Where-Object { Test-Path $_ }
if (-not $found) { Write-Host "Нечего убирать — уже чисто."; exit 0 }

Write-Host "Будут удалены:" -ForegroundColor Cyan
$found | ForEach-Object { Write-Host "  $_" }

foreach ($p in $found) { git rm -r -q --ignore-unmatch -- $p }
foreach ($p in $found) { if (Test-Path $p) { Remove-Item -Recurse -Force -- $p } }

Write-Host "`nПрогоняю тесты..." -ForegroundColor Cyan
& ".venv\Scripts\python" -m pytest -q
if ($LASTEXITCODE -ne 0) {
    throw "Тесты красные. Вернуть всё: git checkout -- . ; git reset"
}

Write-Host "`nГотово. Проверь `git status`, потом закоммить:" -ForegroundColor Green
Write-Host '  git commit -m "Убрал прошлую жизнь проекта: агенты OpenRouter и деплой на Render"'
