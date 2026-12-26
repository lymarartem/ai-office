"""v49: автомерж ждёт проверки GitHub (CI и независимое ревью) на том же коммите."""
import asyncio

from office import ci_gate
from office.bot import OfficeBot
from office.config import Settings
from office.worker import Result, Task


def run(*runs):
    return [{"name": n, "status": s, "conclusion": c} for n, s, c in runs]


# --- verdict ------------------------------------------------------------------

def test_verdict_states():
    assert ci_gate.verdict([])[0] == ci_gate.NONE
    assert ci_gate.verdict(run(("tests", "completed", "success"),
                               ("claude-review", "completed", "success")))[0] == ci_gate.PASS
    assert ci_gate.verdict(run(("tests", "completed", "success"),
                               ("claude-review", "in_progress", None)))[0] == ci_gate.PENDING
    st, why = ci_gate.verdict(run(("tests", "completed", "success"),
                                  ("claude-review", "completed", "failure")))
    assert st == ci_gate.FAIL and "claude-review" in why


def test_failure_wins_over_pending():
    st, _ = ci_gate.verdict(run(("tests", "completed", "failure"),
                                ("claude-review", "queued", None)))
    assert st == ci_gate.FAIL


def test_cancelled_and_action_required_are_not_green():
    for c in ("cancelled", "action_required", "timed_out", "stale", None):
        assert ci_gate.verdict(run(("x", "completed", c)))[0] == ci_gate.FAIL, c


# --- wait ---------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s


def _wait(seq, timeout=100, grace=10, interval=5):
    it = iter(seq)
    clock = Clock()

    def fetch():
        x = next(it)
        if isinstance(x, Exception):
            raise x
        return x
    return asyncio.run(ci_gate.wait(fetch, timeout=timeout, grace=grace, interval=interval,
                                    sleep=clock.sleep, clock=clock))


def test_wait_until_review_finishes():
    pend = run(("tests", "completed", "success"), ("claude-review", "in_progress", None))
    ok = run(("tests", "completed", "success"), ("claude-review", "completed", "success"))
    assert _wait([pend, pend, ok])[0] == ci_gate.PASS


def test_checks_appear_late_are_still_waited_for():
    late = run(("claude-review", "completed", "failure"))
    assert _wait([[], [], late])[0] == ci_gate.FAIL, "пустой список в первые секунды — не «CI нет»"


def test_no_ci_at_all_after_grace():
    assert _wait([[]] * 10, grace=10, interval=5)[0] == ci_gate.NONE


def test_timeout_is_a_failure():
    pend = run(("claude-review", "queued", None))
    st, why = _wait([pend] * 100, timeout=60, interval=20)
    assert st == ci_gate.FAIL and "не дождался" in why


def test_github_hiccup_does_not_end_waiting():
    ok = run(("tests", "completed", "success"))
    assert _wait([RuntimeError("502"), ok])[0] == ci_gate.PASS


# --- бот ----------------------------------------------------------------------

class GH:
    def __init__(self, runs):
        self.runs, self.merged = runs, []

    def checks(self, sha, repo=None):
        return self.runs

    def merge_pr(self, n, sha, repo=None):
        self.merged.append((n, sha, repo))
        return "m3rg3d"


class TG:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, **kw):
        self.sent.append((text, kw.get("reply_markup")))


REPO = "lymarartem/site"


def _bot(tmp_path, runs, repo=REPO):
    bot = OfficeBot(Settings(telegram_token="1:a", owner_id=1, github_token="t",
                             github_repo="o/r", workspace=tmp_path))
    bot.gh = GH(runs)
    bot.CHECKS_GRACE, bot.CHECKS_INTERVAL, bot.CHECKS_TIMEOUT = 0, 0, 1
    bot.store.add_project(repo, "main")
    bot.store.set_active(repo)
    bot.store.set_autonomous(repo, True)
    return bot


def _settle(bot, repo=REPO):
    tg = TG()
    task = Task(5, "t", repo=repo)
    res = Result(ok=True, pr_number=7, tests_passed=True, tests_ran=3, head_sha="abc1234",
                 checklist=True)

    async def go():
        out = await bot.settle(task, res, tg)
        await asyncio.gather(*list(bot._jobs))
        return out
    buttons, extra = asyncio.run(go())
    return buttons, extra, tg


def test_green_checks_merge(tmp_path):
    bot = _bot(tmp_path, run(("tests", "completed", "success"),
                             ("claude-review", "completed", "success")))
    buttons, extra, tg = _settle(bot)
    assert "ждёт проверки" in extra and buttons is None
    assert bot.gh.merged == [(7, "abc1234", REPO)]
    assert "влит автомержем" in tg.sent[-1][0]


def test_red_review_holds_merge_and_gives_buttons(tmp_path):
    bot = _bot(tmp_path, run(("tests", "completed", "success"),
                             ("claude-review", "completed", "failure")))
    _, _, tg = _settle(bot)
    assert bot.gh.merged == []
    text, markup = tg.sent[-1]
    assert "не влит" in text and "claude-review" in text and markup is not None
    assert bot.store.approved_sha(REPO, 7) == "abc1234", "кнопка Merge должна работать"


def test_repo_without_ci_still_merges(tmp_path):
    bot = _bot(tmp_path, [])
    _settle(bot)
    assert bot.gh.merged == [(7, "abc1234", REPO)]


def test_bot_repo_never_waits_or_merges(tmp_path):
    bot = _bot(tmp_path, run(("tests", "completed", "success")), repo="o/r")
    buttons, extra, tg = _settle(bot, repo="o/r")
    assert bot.gh.merged == [] and "ждёт проверки" not in extra
