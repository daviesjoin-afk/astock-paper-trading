"""Offline tests for the live probe's round freshness window."""
from datetime import datetime
import importlib.util
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[1] / "deploy" / "live-health.py"
spec = importlib.util.spec_from_file_location("live_health", path)
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)


class StaleRoundWindowTests(unittest.TestCase):
    def test_each_session_has_a_four_minute_warmup(self):
        for hour, minute, second, active in (
            (9, 30, 13, False), (9, 33, 59, False), (9, 34, 0, True),
            (13, 0, 6, False), (13, 3, 59, False), (13, 4, 0, True),
        ):
            at = datetime(2026, 11, 13, hour, minute, second, tzinfo=health.SH)
            with self.subTest(at=at):
                self.assertEqual(health.is_session_stale_check_active(at), active)

    def test_only_trading_hours_on_weekdays_check_for_stale_rounds(self):
        for day, hour, minute, active in (
            (13, 9, 29, False), (13, 11, 30, True), (13, 12, 0, False),
            (13, 15, 0, True), (13, 15, 1, False), (14, 10, 0, False),
        ):
            at = datetime(2026, 11, day, hour, minute, tzinfo=health.SH)
            with self.subTest(at=at):
                self.assertEqual(health.is_session_stale_check_active(at), active)
