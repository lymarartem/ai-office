"""Замок концепции: DESIGN.lock хранит хеш утверждённого DESIGN.md (v30)."""
import datetime
import importlib.util
from pathlib import Path

import pytest

from office.design import design_hash, read_lock
from office.webcheck import check
from office.worker import gate_violations
from tests.test_webcheck import DESIGN_OK, designed


def _tool():
    spec = importlib.util.spec_from_file_location(
        "design_lock", Path(__file__).resolve().parent.parent / "tools" / "design_lock.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_hash_ignores_line_endings_and_trailing_spaces():
    a = "Тон.\n- bg: #faf7f2  \n- text: #1d1b19\n"
    b = "Тон.\r\n- bg: #faf7f2\r\n- text: #1d1b19\r\n\r\n"
    assert design_hash(a) == design_hash(b)


def test_hash_changes_when_a_word_changes():
    assert design_hash("- mood: тёплый") != design_hash("- mood: холодный")


def test_read_lock_skips_comments_and_blank_lines():
    assert read_lock("\n# заметка\nABC123  # хвост\n") == "abc123"
    assert read_lock("") == "" and read_lock("# только комментарий\n") == ""


def test_without_a_lock_nothing_changes(tmp_path):
    assert check(designed(tmp_path)) == []


def test_matching_lock_passes(tmp_path):
    root = designed(tmp_path)
    (root / "DESIGN.lock").write_text(design_hash(DESIGN_OK) + "\n", encoding="utf-8")
    assert check(root) == []


def test_edited_design_with_a_lock_is_blocked(tmp_path):
    root = designed(tmp_path, design=DESIGN_OK)
    (root / "DESIGN.lock").write_text(design_hash(DESIGN_OK), encoding="utf-8")
    (root / "DESIGN.md").write_text(DESIGN_OK.replace("тёплый", "холодный"), encoding="utf-8")
    out = check(root)
    assert any("изменён после утверждения" in p for p in out), out


def test_an_empty_lock_blocks_instead_of_passing(tmp_path):
    root = designed(tmp_path)
    (root / "DESIGN.lock").write_text("# пусто\n", encoding="utf-8")
    assert any("изменён после утверждения" in p for p in check(root))


def test_the_agent_may_not_touch_the_lock():
    assert gate_violations([("M", "DESIGN.lock")])
    assert gate_violations([("A", "site/DESIGN.lock")])
    assert gate_violations([("M", "DESIGN.md")]) == []


def test_the_tool_locks_and_the_check_accepts(tmp_path):
    root = designed(tmp_path)
    digest = _tool().lock(root, today=datetime.date(2026, 12, 11))
    text = (root / "DESIGN.lock").read_text(encoding="utf-8")
    assert text.startswith(digest) and "2026-12-11" in text
    assert check(root) == []


def test_the_tool_refuses_a_design_without_a_concept(tmp_path):
    root = designed(tmp_path, design="Тон.\n- bg: #faf7f2\n- text: #1d1b19\n- accent: #c2410c\n")
    with pytest.raises(SystemExit):
        _tool().lock(root)
    assert not (root / "DESIGN.lock").exists()


def test_the_tool_refuses_a_missing_design(tmp_path):
    with pytest.raises(SystemExit):
        _tool().lock(tmp_path)


def test_the_rules_tell_the_agent_not_to_touch_a_locked_design():
    from office.design import rules_block
    assert "DESIGN.lock" in rules_block() and "не меняй вообще" in rules_block()
