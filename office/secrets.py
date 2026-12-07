"""Досмотр изменений перед коммитом.

Воркер делает `git add -A` и пушит всё, что агент оставил в папке. Один забытый
файл с ключом — и секрет уезжает в публичный репозиторий навсегда: удаление коммита
его оттуда уже не вернёт. Поэтому перед коммитом изменения досматриваются.

Здесь намеренно мало умных эвристик: лучше изредка заблокировать лишнее
и заставить человека посмотреть, чем один раз пропустить ключ.
"""
import re
from pathlib import Path

MAX_SCAN_BYTES = 512 * 1024     # большие файлы не читаем целиком
MAX_FILE_BYTES = 5 * 1024 * 1024  # в репозиторий сайта такому не место

# Имена, которых в репозитории быть не должно
SECRET_NAMES = {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519",
                "credentials.json", "service-account.json", ".npmrc", ".pypirc",
                ".git-credentials", "secrets.json"}
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore")

# Папки, которые агент мог нагенерировать и которые не должны попадать в историю
JUNK_DIRS = {"node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
             "dist", "build", ".next", ".cache"}

# Сами секреты в тексте файла
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("токен GitHub", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("токен GitHub", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{50,}\b")),
    ("ключ Anthropic", re.compile(r"\bsk-ant-[A-Za-z0-9\-_]{20,}\b")),
    ("ключ OpenAI", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{40,}\b")),
    ("токен Telegram", re.compile(r"\b\d{8,12}:AA[A-Za-z0-9_-]{30,}\b")),
    ("ключ AWS", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("приватный ключ", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("строка подключения", re.compile(r"\b(?:postgres|mysql|mongodb)(?:\+\w+)?://[^\s:@/]+:[^\s@/]+@")),
)


def _is_text(blob: bytes) -> bool:
    return b"\x00" not in blob[:8000]


def scan_path(path: Path, rel: str) -> list[str]:
    """Что не так с одним файлом. Пустой список — всё в порядке."""
    name = rel.rsplit("/", 1)[-1]
    parts = set(rel.split("/")[:-1])

    if parts & JUNK_DIRS:
        return [f"{rel}: это сгенерированная папка, в репозитории ей не место"]
    if name in SECRET_NAMES or name.endswith(SECRET_SUFFIXES):
        return [f"{rel}: файл с секретами не должен попадать в репозиторий"]

    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size > MAX_FILE_BYTES:
        return [f"{rel}: {size // 1024 // 1024} МБ — слишком большой файл для репозитория"]

    try:
        blob = path.read_bytes()[:MAX_SCAN_BYTES]
    except OSError:
        return []
    if not _is_text(blob):
        return []
    text = blob.decode("utf-8", errors="replace")
    found = []
    for label, pattern in PATTERNS:
        if pattern.search(text):
            found.append(f"{rel}: похоже на {label}")
    return found


def scan(repo_dir: Path, changes: list[tuple[str, str]]) -> list[str]:
    """Досматривает добавленные и изменённые файлы. Удалённые не трогаем."""
    problems = []
    for status, rel in changes:
        if status.startswith("D"):
            continue
        problems += scan_path(repo_dir / rel, rel.replace("\\", "/"))
    return problems
