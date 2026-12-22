"""v44: переводы строк в изменениях агента — как в репозитории.

Живой повод: задача #27 (agency-site) — новые файлы агента с LF в репозитории с
CRLF, пункт приёмки «не сделано», Merge заблокирован.
"""
import asyncio
import subprocess

from office import eol
from office.config import Settings
from office.worker import Worker

LS = ("i/crlf  w/crlf  attr/                 \ta.html\n"
      "i/crlf  w/crlf  attr/                 \tb.html\n"
      "i/crlf  w/crlf  attr/                 \tc.css\n"
      "i/lf    w/lf    attr/                 \tnew.html\n"
      "i/lf    w/lf    attr/text eol=lf      \tscript.sh\n"
      "i/-text w/-text attr/                 \tfont.woff2\n")


def test_style_and_convert():
    assert eol.style(b"a\r\nb\r\n") == eol.CRLF
    assert eol.style(b"a\nb\n") == eol.LF
    assert eol.style(b"no newline") is None
    assert eol.convert(b"a\nb\r\nc\n", eol.CRLF) == b"a\r\nb\r\nc\r\n"
    assert eol.convert(b"a\r\nb\r\n", eol.LF) == b"a\nb\n"


def test_parse_ls_eol():
    files = eol.parse_ls_eol(LS)
    assert files["a.html"] == ("crlf", "")
    assert files["script.sh"] == ("lf", "text eol=lf")


def test_new_file_takes_the_repo_majority():
    want = eol.plan(["new.html"], {}, eol.parse_ls_eol(LS))
    assert want == {"new.html": eol.CRLF}


def test_existing_file_keeps_its_own_style():
    want = eol.plan(["a.html"], {"a.html": eol.LF}, eol.parse_ls_eol(LS))
    assert want == {"a.html": eol.LF}


def test_gitattributes_rule_wins():
    assert "script.sh" not in eol.plan(["script.sh"], {}, eol.parse_ls_eol(LS))


def test_no_clear_majority_means_hands_off():
    ls = "i/crlf w/crlf attr/ \ta\ni/lf w/lf attr/ \tb\n"
    assert eol.plan(["new"], {}, eol.parse_ls_eol(ls)) == {}


def test_apply_skips_binary_and_converts_text(tmp_path):
    (tmp_path / "t.html").write_bytes(b"<p>\n</p>\n")
    (tmp_path / "f.bin").write_bytes(b"\0\n\n")
    fixed = eol.apply(tmp_path, {"t.html": eol.CRLF, "f.bin": eol.CRLF, "gone": eol.CRLF})
    assert fixed == ["t.html"]
    assert (tmp_path / "t.html").read_bytes() == b"<p>\r\n</p>\r\n"
    assert (tmp_path / "f.bin").read_bytes() == b"\0\n\n"


def git(cwd, *args):
    subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=cwd, check=True,
                   capture_output=True)


def test_worker_normalizes_a_crlf_repo(tmp_path):
    """Как agency-site: репо с CRLF, агент добавил файл с LF и правил старый."""
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "core.autocrlf", "false")
    for name in ("a.html", "b.html", "c.css"):
        (repo / name).write_bytes(b"x\r\ny\r\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True).stdout.strip()
    (repo / "new.html").write_bytes(b"<p>\n</p>\n")          # новый, LF
    (repo / "a.html").write_bytes(b"x\r\ny\r\nz\n")          # смешанный
    (repo / "c.css").unlink()                                # удалён — не трогаем

    w = Worker.__new__(Worker)
    w.cfg = Settings(workspace=tmp_path)
    w.repo_dir = repo

    async def run(*args, stdout_only=False, check=True, **_):
        r = subprocess.run(list(args), cwd=repo, capture_output=True, text=True)
        return r.returncode, r.stdout

    w._run = run
    fixed = asyncio.run(w.normalize_eol(base))
    assert sorted(fixed) == ["a.html", "new.html"]
    assert (repo / "new.html").read_bytes() == b"<p>\r\n</p>\r\n"
    assert (repo / "a.html").read_bytes() == b"x\r\ny\r\nz\r\n"
