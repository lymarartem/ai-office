"""Вес проверки, а не только её исход.

Зелёный прогон без единого теста — не проверка. Отличить его от настоящего
можно только по числу, и эти тесты сторожат именно число.
"""
import pytest

from office import testcount


@pytest.mark.parametrize("out, expected", [
    ("305 passed in 18.14s", 305),
    ("1 failed, 24 passed in 0.45s", 24),
    ("Tests:  12 passed, 12 total", 12),
    ("12 passing (34ms)", 12),
    ("test result: ok. 12 passed; 0 failed; 0 ignored", 12),
    ("no tests ran in 0.01s", 0),
    ("collected 0 items", 0),
    ("?   example/pkg [no test files]", 0),
    ("ok  example/pkg 0.102s", None),
    ("", None),
    ("всё сломалось", None),
])
def test_count_reads_known_formats(out, expected):
    assert testcount.count(out) == expected


@pytest.mark.parametrize("name, out, expected", [
    ("node --test", "# pass 12\n# fail 0", 12),
    ("go test -v", "--- PASS: TestA (0.00s)\n--- PASS: TestB (0.00s)\nPASS", 2),
    ("go без -v", "ok  example/pkg 0.102s", None),
])
def test_counts_the_runners_an_unfamiliar_stack_brings(name, out, expected):
    """Движок заявляет, что берёт любой стек. Значит и считать надо любой."""
    assert testcount.count(out) == expected


def test_go_subtests_do_not_inflate_the_number():
    """Подтесты печатаются с отступом. Завышенное число хуже отсутствующего:
    на него смотрят и верят ему."""
    out = ("--- PASS: TestA (0.00s)\n"
           "    --- PASS: TestA/первый (0.00s)\n"
           "    --- PASS: TestA/второй (0.00s)\n"
           "--- PASS: TestB (0.00s)\n")
    assert testcount.count(out) == 2


def test_last_total_wins_in_a_multi_package_run():
    """У многопакетного прогона итог печатается последним."""
    out = "pkg/a: 2 passed in 0.1s\npkg/b: 3 passed in 0.1s\n5 passed in 0.3s"
    assert testcount.count(out) == 5


def test_zero_tests_is_not_silence():
    """Ноль и «не знаю» — разные ответы, и путать их нельзя."""
    assert testcount.count("no tests ran") == 0
    assert testcount.count("ok  pkg 0.1s") is None


@pytest.mark.parametrize("n, tail", [
    (1, "выполнен 1 тест"), (2, "выполнено 2 теста"), (5, "выполнено 5 тестов"),
    (11, "выполнено 11 тестов"), (21, "выполнен 21 тест"), (22, "выполнено 22 теста"),
    (111, "выполнено 111 тестов"), (305, "выполнено 305 тестов"),
])
def test_describe_counts_in_russian(n, tail):
    assert testcount.describe(True, n) == tail


def test_describe_is_silent_when_nothing_ran_at_all():
    assert testcount.describe(None, None) == ""


def test_describe_admits_it_does_not_know():
    assert testcount.describe(True, None) == "число тестов определить не вышло"


def test_describe_names_the_empty_run_plainly():
    assert "ни одного теста" in testcount.describe(True, 0)
