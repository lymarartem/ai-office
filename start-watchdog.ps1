# Сторож AI Office. Запускать в отдельном окне, рядом с ботом.
#   .\start-watchdog.ps1
#
# Он НЕ убивает бота. Поднимает заново только тогда, когда процесса точно нет
# (замок свободен). Если бот жив, но перестал отмечаться, — пишет владельцу в Telegram
# и не трогает: сторож, решающий сам снять рабочий процесс, опаснее его отсутствия.
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot
& ".\.venv\Scripts\python.exe" -m office.watchdog
