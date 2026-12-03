"""The history-refresh wrapper must decide from the market, not the clock.

`already_current` used to answer "is the file up to date?" with "does it end on
the previous session?". That is right for the 00:20 timer and wrong for any
other moment: on 2026-11-30 a manual run at 23:01 reported `already_current
through_day=2026-11-27` and skipped the rebuild, even though 11-30 had closed
eight hours earlier and its official package was published. The file then sat
three sessions behind, and the next open would have scored every trend and
breakout factor on stale history.

These tests run the guard that ships, extracted from the script by the shell
function it lives in, so a future edit cannot pass by being tested separately
from itself.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

WRAPPER = Path(__file__).resolve().parents[1] / "deploy" / "history-refresh.sh"
SHANGHAI = timezone(timedelta(hours=8))


def guard_source() -> str:
    """The Python heredoc inside `already_current`, verbatim."""
    text = WRAPPER.read_text(encoding="utf-8")
    start = text.index("already_current() {")
    open_marker = text.index("<<'PY'\n", start) + len("<<'PY'\n")
    end = text.index("\nPY\n", open_marker)
    return text[open_marker:end]


class HistoryRefreshGuardTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        # A calendar with no holidays in the window under test, so weekend
        # rolling is what the guard exercises.
        (self.root / "calendar.json").write_text(json.dumps({
            "coverage_start": "2026-01-01",
            "coverage_end": "2026-12-31",
            "holidays": [],
        }), encoding="utf-8")
        self.universe = self.root / "universe.txt"
        self.universe.write_text("600000.SH\n600001.SH\n", encoding="utf-8")
        self.out = self.root / "history.json"
        self.guard = self.root / "guard.py"

    def tearDown(self):
        self._dir.cleanup()

    def write_history(self, through_day: str, days: int = 60):
        series = [1_000] * days
        self.out.write_text(json.dumps({
            "through_day": through_day,
            "days": days,
            "per_symbol": {"600000.SH": series, "600001.SH": series},
        }), encoding="utf-8")

    def run_guard(self, now: datetime) -> tuple[int, str]:
        """Run the shipped guard at a fixed instant."""
        source = guard_source()
        # Freeze `datetime.now` to the instant under test without editing the
        # guard's logic: shadow the name it calls.
        frozen = (
            "from datetime import datetime as _real\n"
            f"_FIXED = _real.fromisoformat({now.isoformat()!r})\n"
            "class datetime(_real):\n"
            "    @classmethod\n"
            "    def now(cls, tz=None):\n"
            "        return _FIXED.astimezone(tz) if tz else _FIXED\n"
        )
        body = source.replace(
            "from datetime import date, datetime, time, timedelta, timezone",
            "from datetime import date, time, timedelta, timezone\n" + frozen,
        )
        self.guard.write_text(body, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(self.guard), str(self.out),
             str(self.root / "calendar.json"), str(self.universe)],
            capture_output=True, text=True, timeout=60,
        )
        return result.returncode, result.stdout.strip()

    def test_the_0020_timer_is_satisfied_by_the_previous_session(self):
        # Monday 00:20: Friday is the newest closed session.
        self.write_history("2026-11-27")
        code, printed = self.run_guard(datetime(2026, 11, 30, 0, 20, tzinfo=SHANGHAI))
        self.assertEqual(code, 0, "the timer must not re-fetch when Friday is covered")
        self.assertEqual(printed, "2026-11-27")

    def test_after_the_close_the_same_day_is_required(self):
        # The bug: at 23:01 on Monday this returned "already current" while
        # Monday had closed and its package was published. The file was three
        # sessions behind.
        self.write_history("2026-11-27")
        code, _ = self.run_guard(datetime(2026, 11, 30, 23, 1, tzinfo=SHANGHAI))
        self.assertNotEqual(code, 0, "after the close, Monday must be required")

    def test_after_the_close_with_monday_present_it_is_current(self):
        self.write_history("2026-11-30")
        code, printed = self.run_guard(datetime(2026, 11, 30, 23, 1, tzinfo=SHANGHAI))
        self.assertEqual(code, 0)
        self.assertEqual(printed, "2026-11-30")

    def test_during_the_session_today_is_not_expected(self):
        # 14:00 Monday: today has not closed, so Friday is still the target and
        # a file ending on Friday is complete.
        self.write_history("2026-11-27")
        code, printed = self.run_guard(datetime(2026, 11, 30, 14, 0, tzinfo=SHANGHAI))
        self.assertEqual(code, 0)
        self.assertEqual(printed, "2026-11-27")

    def test_the_close_boundary_counts_as_sealed(self):
        self.write_history("2026-11-27")
        code, _ = self.run_guard(datetime(2026, 11, 30, 15, 0, tzinfo=SHANGHAI))
        self.assertNotEqual(code, 0, "15:00 is after the session, not during it")

    def test_a_saturday_run_rolls_back_to_friday(self):
        self.write_history("2026-11-27")
        code, printed = self.run_guard(datetime(2026, 11, 28, 0, 20, tzinfo=SHANGHAI))
        self.assertEqual(code, 0)
        self.assertEqual(printed, "2026-11-27")

    def test_a_short_series_is_not_current(self):
        # Coverage, not just the date: a file that ends on the right day but
        # holds too few closes cannot feed the factors.
        self.write_history("2026-11-30", days=10)
        code, _ = self.run_guard(datetime(2026, 11, 30, 23, 1, tzinfo=SHANGHAI))
        self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
