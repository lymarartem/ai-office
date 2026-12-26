"""Досмотр перед коммитом: утёкший в публичный репозиторий ключ уже не отозвать."""
import pytest

from office import secrets
from office.secrets import scan, scan_path

TOKENS = [
    ("ghp_" + "a" * 36, "токен GitHub"),
    ("github_pat_" + "b" * 60, "токен GitHub"),
    ("sk-ant-api03-" + "c" * 40, "ключ Anthropic"),
    ("sk-proj-" + "d" * 48, "ключ OpenAI"),
    ("8952083899:AA" + "e" * 33, "токен Telegram"),
    ("AKIAIOSFODNN7EXAMPLE", "ключ AWS"),
    ("-----BEGIN RSA PRIVATE KEY-----", "приватный ключ"),
    ("postgres://user:hunter2@db.example.com:5432/app", "строка подключения"),
]


@pytest.mark.parametrize("secret,label", TOKENS)
def test_secret_in_any_file_is_caught(tmp_path, secret, label):
    f = tmp_path / "config.js"
    f.write_text(f"const key = '{secret}';", encoding="utf-8")
    problems = scan_path(f, "config.js")
    assert problems and label in problems[0]


@pytest.mark.parametrize("name", [".env", "id_rsa", "credentials.json", "server.pem",
                                  ".git-credentials"])
def test_secret_files_are_refused_by_name(tmp_path, name):
    f = tmp_path / name
    f.write_text("ничего особенного", encoding="utf-8")
    assert scan_path(f, name)


@pytest.mark.parametrize("rel", ["node_modules/pkg/index.js", "dist/app.js",
                                 ".venv/lib/x.py", "build/out.css"])
def test_generated_folders_are_refused(tmp_path, rel):
    f = tmp_path / "x"
    f.write_text("x", encoding="utf-8")
    assert scan_path(f, rel)


def test_ordinary_site_files_pass(tmp_path):
    f = tmp_path / "index.html"
    f.write_text("<h1>Frisør</h1><p>Ring oss på 21 00 00 00</p>", encoding="utf-8")
    assert scan_path(f, "index.html") == []


def test_example_file_with_placeholder_passes(tmp_path):
    """.env.example с заглушками — нормальная часть репозитория."""
    f = tmp_path / ".env.example"
    f.write_text("GITHUB_TOKEN=github_pat_...\nTELEGRAM_BOT_TOKEN=123456:ABC...",
                 encoding="utf-8")
    assert scan_path(f, ".env.example") == []


def test_huge_file_is_refused(tmp_path):
    f = tmp_path / "video.bin"
    f.write_bytes(b"\x01" * (6 * 1024 * 1024))
    assert any("слишком большой" in p for p in scan_path(f, "video.bin"))


def test_binary_file_is_not_scanned_as_text(tmp_path):
    f = tmp_path / "logo.png"
    f.write_bytes(b"\x89PNG\x00\x00ghp_" + b"a" * 36)
    assert scan_path(f, "logo.png") == []


def test_deleted_files_are_not_scanned(tmp_path):
    assert scan(tmp_path, [("D", ".env")]) == []


def test_scan_walks_all_changes(tmp_path):
    (tmp_path / "ok.html").write_text("<h1>ok</h1>", encoding="utf-8")
    (tmp_path / "bad.js").write_text("key='ghp_" + "z" * 36 + "'", encoding="utf-8")
    problems = scan(tmp_path, [("A", "ok.html"), ("A", "bad.js")])
    assert len(problems) == 1 and "bad.js" in problems[0]


def test_telegram_token_redacted_inside_api_url():
    """Единственное место, где токен бота реально оказывается в тексте.

    httpx кладёт в сообщение исключения полный URL запроса, а в URL бота токен
    стоит сразу после "bot". Прежний шаблон начинался с \\b, границы слова между
    "t" и цифрой нет, и именно этот случай проходил мимо. Проверка не опирается
    на окружение: у сторожа токена в env нет, а crash.log он пишет.
    """
    token = "8123456789:AAFxxYYzzWWqq-1234567890abcdefGHI"
    text = f"NetworkError at https://api.telegram.org/bot{token}/sendMessage"
    out = secrets.redact(text)
    assert token not in out
    assert "api.telegram.org" in out


def test_long_number_is_not_mistaken_for_a_token():
    text = "order 12345 total 998877665544332211 units"
    assert secrets.redact(text) == text
