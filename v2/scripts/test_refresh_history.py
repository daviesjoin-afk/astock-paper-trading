from __future__ import annotations

import contextlib
import io
import json
from datetime import date, timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError


sys.path.insert(0, str(Path(__file__).resolve().parent))
import refresh_history  # noqa: E402


class RefreshHistoryAbortTest(unittest.TestCase):
    def setUp(self) -> None:
        refresh_history.SOURCE_ABORT.clear()
        refresh_history.SOURCE_ABORT_REASON = ""
        refresh_history.FORMAT_ISSUES = 0
        refresh_history.reset_pacing()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # A private wall file per test: the production memory records that
        # this host hit the source's rate limit today, and a test must never
        # write or clear it.
        self.wall = Path(tmp.name) / "wall"
        patcher = mock.patch.object(refresh_history, "WALL_FILE", self.wall)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_501_aborts_without_retrying(self) -> None:
        calls = 0

        def unavailable(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise HTTPError(
                "https://example.invalid",
                501,
                "Not Implemented",
                {},
                io.BytesIO(b""),
            )

        with mock.patch.object(refresh_history.urllib.request, "urlopen", unavailable):
            symbol, rows = refresh_history.fetch("SH600000", 70)

        self.assertEqual(("SH600000", None), (symbol, rows))
        self.assertEqual(1, calls)
        self.assertTrue(refresh_history.SOURCE_ABORT.is_set())
        self.assertEqual("HTTP 501", refresh_history.SOURCE_ABORT_REASON)

    def test_scheduled_refresh_skips_only_fresh_complete_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            universe = root / "universe.txt"
            out = root / "history-closes.json"
            calendar = root / "calendar.json"
            universe.write_text("SH600000\nSZ000001\n", encoding="utf-8")
            calendar.write_text(json.dumps({"coverage_start": "2026-01-01",
                                            "coverage_end": "2026-12-31", "holidays": [
                                                {"start": "2026-10-01", "end": "2026-10-07"},
                                            ]}), encoding="utf-8")
            argv = ["refresh_history.py", "--universe", str(universe), "--out", str(out),
                    "--skip-current-calendar", str(calendar)]
            cases = [
                (date(2026, 11, 30), "2026-11-27", 2, 0),
                (date(2026, 10, 8), "2026-09-30", 2, 0),
                (date(2026, 11, 30), "2026-11-26", 2, 1),
                (date(2026, 11, 30), "2026-11-27", 1, 1),
                (date(2027, 1, 4), "2026-12-31", 2, 1),
            ]
            for today, through_day, coverage, expected_exit in cases:
                with self.subTest(today=today, through_day=through_day, coverage=coverage):
                    payload = json.dumps({"through_day": through_day, "days": 60,
                                          "per_symbol": {symbol: [1000] * 60 for symbol in
                                                         ["SH600000", "SZ000001"][:coverage]}})
                    out.write_text(payload, encoding="utf-8")
                    with mock.patch.object(sys, "argv", argv), \
                         mock.patch.object(refresh_history, "datetime") as clock, \
                         mock.patch.object(refresh_history, "fetch",
                                           side_effect=lambda symbol, *_: (symbol, None)) as fetch, \
                         contextlib.redirect_stdout(io.StringIO()) as output, \
                         contextlib.redirect_stderr(io.StringIO()):
                        clock.now.return_value.date.return_value = today
                        self.assertEqual(refresh_history.main(), expected_exit)
                    self.assertEqual("already_current" in output.getvalue(), expected_exit == 0)
                    self.assertEqual(fetch.call_count, 0 if expected_exit == 0 else 2)
                    self.assertEqual(out.read_text(encoding="utf-8"), payload)

    def test_aborted_source_skips_network(self) -> None:
        refresh_history.SOURCE_ABORT.set()
        with mock.patch.object(
            refresh_history.urllib.request,
            "urlopen",
            side_effect=AssertionError("network must not be called"),
        ):
            symbol, rows = refresh_history.fetch("SH600000", 70)

        self.assertEqual(("SH600000", None), (symbol, rows))

    def test_adjusted_only_response_is_rejected(self) -> None:
        payload = json.dumps({
            "data": {
                "sh600000": {
                    "qfqday": [["2026-11-25", "1", "10.00"]],
                },
            },
        }).encode()
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = payload

        with mock.patch.object(
            refresh_history.urllib.request,
            "urlopen",
            return_value=response,
        ):
            symbol, rows = refresh_history.fetch("SH600000", 70)

        self.assertEqual(("SH600000", None), (symbol, rows))
        self.assertEqual(1, refresh_history.FORMAT_ISSUES)

    def test_permanent_http_error_is_not_retried(self) -> None:
        calls = 0

        def not_found(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise HTTPError(
                "https://example.invalid",
                404,
                "Not Found",
                {},
                io.BytesIO(b""),
            )

        with mock.patch.object(
            refresh_history.urllib.request,
            "urlopen",
            not_found,
        ):
            symbol, rows = refresh_history.fetch("SH600000", 70)

        self.assertEqual(("SH600000", None), (symbol, rows))
        self.assertEqual(1, calls)
        self.assertFalse(refresh_history.SOURCE_ABORT.is_set())

    def test_403_aborts_the_source_after_one_request(self) -> None:
        calls = 0

        def forbidden(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise HTTPError(
                "https://example.invalid",
                403,
                "Forbidden",
                {},
                io.BytesIO(b""),
            )

        with mock.patch.object(
            refresh_history.urllib.request,
            "urlopen",
            forbidden,
        ):
            symbol, rows = refresh_history.fetch("SH600000", 70)

        self.assertEqual(("SH600000", None), (symbol, rows))
        self.assertEqual(1, calls)
        self.assertTrue(refresh_history.SOURCE_ABORT.is_set())
        self.assertEqual("HTTP 403", refresh_history.SOURCE_ABORT_REASON)

    def test_main_keeps_existing_file_when_source_aborts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            universe = root / "universe.txt"
            out = root / "history-closes.json"
            universe.write_text("SH600000\nSZ000001\n", encoding="utf-8")
            out.write_text('{"sentinel":true}', encoding="utf-8")
            refresh_history.SOURCE_ABORT.set()
            refresh_history.SOURCE_ABORT_REASON = "HTTP 501"

            argv = [
                "refresh_history.py",
                "--universe",
                str(universe),
                "--out",
                str(out),
            ]
            stderr = io.StringIO()
            with mock.patch.object(sys, "argv", argv), contextlib.redirect_stderr(stderr):
                result = refresh_history.main()

            self.assertEqual(5, result)
            self.assertEqual('{"sentinel":true}', out.read_text(encoding="utf-8"))
            self.assertIn("history source unavailable", stderr.getvalue())

    def test_main_refuses_a_build_below_90_percent_coverage(self) -> None:
        days = [
            (date(2026, 9, 1) + timedelta(days=index)).isoformat()
            for index in range(20)
        ]
        good = {f"SH{600000 + index:06d}" for index in range(8)}

        def fake_fetch(symbol, _n, _deadline):
            if symbol not in good:
                return symbol, None
            return symbol, [(day, 1000) for day in days]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            universe = root / "universe.txt"
            out = root / "history-closes.json"
            universe.write_text("\n".join(sorted(good)) + "\nSH600008\nSH600009\n",
                                encoding="utf-8")
            out.write_text('{"sentinel":true}', encoding="utf-8")
            argv = [
                "refresh_history.py",
                "--universe",
                str(universe),
                "--out",
                str(out),
                "--workers",
                "2",
            ]
            stderr = io.StringIO()
            with mock.patch.object(refresh_history, "fetch", fake_fetch), \
                 mock.patch.object(sys, "argv", argv), \
                 contextlib.redirect_stderr(stderr):
                result = refresh_history.main()

            self.assertEqual(4, result)
            self.assertEqual('{"sentinel":true}', out.read_text(encoding="utf-8"))
            self.assertIn("below 90%", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()


class WallMemoryTest(RefreshHistoryAbortTest):
    """A 501 means the address is over budget; the day is written down."""

    def test_a_501_records_the_wall_for_today(self) -> None:
        def unavailable(*_args, **_kwargs):
            raise HTTPError("https://example.invalid", 501, "Not Implemented",
                             {}, io.BytesIO(b""))

        with mock.patch.object(refresh_history.urllib.request, "urlopen", unavailable):
            refresh_history.fetch("SH600000", 70)

        self.assertEqual("HTTP 501", refresh_history.walled_today())
        self.assertTrue(self.wall.is_file())

    def test_a_walled_day_makes_the_next_run_refuse_without_a_request(self) -> None:
        refresh_history.hit_wall("HTTP 501")
        self.assertEqual("HTTP 501", refresh_history.walled_today())

        out = Path(self.wall.parent) / "history.json"
        out.write_text('{"sentinel":true}', encoding="utf-8")
        universe = Path(self.wall.parent) / "universe.txt"
        universe.write_text("SH600000" + chr(10), encoding="utf-8")
        argv = ["refresh_history.py", "--universe", str(universe), "--out", str(out)]
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", argv),              mock.patch.object(refresh_history.urllib.request, "urlopen",
                               side_effect=AssertionError("must not touch the source")),              contextlib.redirect_stderr(stderr):
            self.assertEqual(5, refresh_history.main())

        self.assertIn("already refused this address today", stderr.getvalue())
        self.assertEqual('{"sentinel":true}', out.read_text(encoding="utf-8"))

    def test_yesterdays_wall_does_not_block_today(self) -> None:
        refresh_history.hit_wall("HTTP 501", today="2026-11-29")
        self.assertIsNone(refresh_history.walled_today(today="2026-11-30"))
        self.assertEqual("HTTP 501", refresh_history.walled_today(today="2026-11-29"))

    def test_a_404_does_not_spend_the_days_budget(self) -> None:
        def not_found(*_args, **_kwargs):
            raise HTTPError("https://example.invalid", 404, "Not Found",
                             {}, io.BytesIO(b""))

        with mock.patch.object(refresh_history.urllib.request, "urlopen", not_found):
            refresh_history.fetch("SH600000", 70)

        # A missing series is this symbol's problem, not the source's.
        self.assertIsNone(refresh_history.walled_today())
        self.assertFalse(self.wall.exists())

    def test_an_unwritable_wall_does_not_raise(self) -> None:
        # `hit_wall` runs inside the failure path; raising here would replace
        # the real error with an OSError about a log file. Make the parent a
        # regular file, so mkdir genuinely fails.
        blocker = Path(self.wall.parent) / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        refresh_history.hit_wall("HTTP 501", wall_file=blocker / "wall")
        self.assertIsNone(refresh_history.walled_today(wall_file=blocker / "wall"))

    def test_requests_are_spaced_at_the_configured_rate(self) -> None:
        clock = [100.0]
        fired = []
        sleeps = []

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        with mock.patch.object(refresh_history.time, "monotonic", lambda: clock[0]),              mock.patch.object(refresh_history.time, "sleep", fake_sleep):
            refresh_history.reset_pacing()
            for _ in range(5):
                fired.append(refresh_history.pace())

        gaps = [b - a for a, b in zip(fired, fired[1:])]
        self.assertTrue(all(gap >= 1.0 / refresh_history.REFRESH_QPS - 1e-9 for gap in gaps),
                        f"requests fired closer than the rate: {gaps}")

