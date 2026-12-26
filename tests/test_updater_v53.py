"""v53: сторож называет упавший тест, а не только «1 failed»."""
from office.updater import Updater


def test_failed_test_names_are_reported(tmp_path):
    out = ("....F\nFAILED tests/test_x.py::test_y - UnicodeEncodeError: 'charmap'\n"
           "1 failed, 175 passed in 132.52s")

    def run(*a, cwd=None, timeout=0):
        return (1, out) if "pytest" in a else (0, "")
    u = Updater(repo=tmp_path, workspace=tmp_path, run=run, ci_green=lambda s: True,
                bot_running=lambda: True, start_bot=lambda: None, tell=lambda t: None,
                fresh_since=lambda s: False)
    ok, why = u._test("abc")
    assert not ok and "tests/test_x.py::test_y" in why and "1 failed" in why
