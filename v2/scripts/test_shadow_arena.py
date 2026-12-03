#!/usr/bin/env python3
from __future__ import annotations

from datetime import date, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shadow_arena as arena

POLICY = {"kind": "weak_entry_buffer", "points": 5}


def days(count, start=date(2026, 11, 2)):
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


class PolicyTests(unittest.TestCase):
    def test_allowlist_and_safe_bounds(self):
        self.assertEqual(arena.validate_arena_policy(POLICY), POLICY)
        self.assertEqual(arena.validate_arena_policy({"kind": "weak_entry_pause"}),
                         {"kind": "weak_entry_pause"})
        self.assertEqual(arena.validate_arena_policy(
            {"kind": "steady_hold_buffer", "buffer": 20})["buffer"], 20)

    def test_forbidden_keys_and_unknown_or_unsafe_parameters_are_rejected(self):
        bad = [{"kind": "baseline"}, {"kind": "weak_entry_buffer", "points": 0},
               {"kind": "weak_entry_buffer", "points": 16},
               {"kind": "weak_entry_buffer", "points": True},
               {"kind": "weak_entry_buffer", "points": 5.0},
               {"kind": "weak_entry_pause", "points": 5},
               {"kind": "steady_hold_buffer", "buffer": 21},
               {"kind": "steady_hold_buffer", "points": 5},
               {"kind": "weak_entry_pause", "hard_stop": -1}]
        bad += [{"kind": "weak_entry_pause", key: 1} for key in arena.FORBIDDEN_KEYS]
        for policy in bad:
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                arena.validate_arena_policy(policy)


class ArenaTests(unittest.TestCase):
    def setUp(self):
        self.state = arena.load_arena_state(Path("nonexistent-arena-root"))

    def record(self, state, day, excess, dd=100, baseline_dd=100, fills=2,
               candidate_id="c1", policy=POLICY):
        return arena.record_shadow_day(
            state, candidate_id=candidate_id, policy=policy, day=day,
            paired_return_bps=excess, shadow_drawdown_bps=dd,
            baseline_drawdown_bps=baseline_dd, fills=fills)

    def test_same_day_is_idempotent_and_updates_instead_of_adding(self):
        for day in days(5):
            self.record(self.state, day, 20)
        self.record(self.state, days(5)[-1], 25)
        candidate = self.state["candidates"]["c1"]
        self.assertEqual(len(candidate["days"]), 5)
        self.assertEqual(arena.build_leaderboard(self.state, days(5)[-1])[
            "candidates"][0]["cum_excess_bps"], 105)
        self.record(self.state, days(5)[-1], 25)
        first = arena.evaluate_transitions(self.state, days(5)[-1])
        self.assertEqual(len(first), 1)
        self.assertEqual(arena.evaluate_transitions(self.state, days(5)[-1]), [])
        self.assertEqual(len(self.state["transitions"]), 1)
        self.assertEqual(self.state["candidates"]["c1"]["status"], "canary")

    def test_shadow_promotion_requires_five_days_excess_win_rate_and_drawdown_gate(self):
        for day in days(4):
            self.record(self.state, day, 20)
        self.assertEqual(arena.evaluate_transitions(self.state, days(4)[-1]), [])
        self.record(self.state, days(5)[-1], 20)
        events = arena.evaluate_transitions(self.state, days(5)[-1])
        self.assertEqual([(e["from"], e["to"]) for e in events], [("shadow", "canary")])
        leaderboard = arena.build_leaderboard(self.state, days(5)[-1])["candidates"][0]
        self.assertEqual(leaderboard["allocation_bps"], 2000)
        self.assertEqual(leaderboard["win_rate"], 1.0)
        self.assertEqual(leaderboard["days"], 5)

    def test_shadow_rejects_high_excess_with_bad_drawdown(self):
        for day in days(5):
            self.record(self.state, day, 100, dd=180, baseline_dd=100)
        self.assertEqual(arena.evaluate_transitions(self.state, days(5)[-1]), [])
        self.assertEqual(self.state["candidates"]["c1"]["status"], "shadow")

    def test_shadow_rejects_low_win_rate(self):
        for day, excess in zip(days(5), (100, -1, -1, -1, -1)):
            self.record(self.state, day, excess)
        self.assertEqual(arena.evaluate_transitions(self.state, days(5)[-1]), [])

    def test_canary_to_live_requires_five_additional_days(self):
        for day in days(5):
            self.record(self.state, day, 20)
        arena.evaluate_transitions(self.state, days(5)[-1])
        for day in days(10)[5:]:
            self.record(self.state, day, 20, dd=150, baseline_dd=100)
            events = arena.evaluate_transitions(self.state, day)
        self.assertEqual([(e["from"], e["to"]) for e in events], [("canary", "live")])
        self.assertIn("drawdown_gate", events[0]["reasons"])
        row = arena.build_leaderboard(self.state, days(10)[-1])["candidates"][0]
        self.assertEqual(row["allocation_bps"], 10000)

    def test_canary_stays_canary_when_drawdown_worsens_by_100_bps(self):
        trial_days = days(10)
        for day in trial_days[:5]:
            self.record(self.state, day, 20)
        arena.evaluate_transitions(self.state, trial_days[4])
        self.assertEqual(self.state["candidates"]["c1"]["status"], "canary")

        for day in trial_days[5:]:
            self.record(self.state, day, 20, dd=200 if day == trial_days[5] else 100,
                        baseline_dd=100)
        events = arena.evaluate_transitions(self.state, trial_days[-1])
        self.assertEqual(self.state["candidates"]["c1"]["status"], "canary")
        self.assertEqual(events, [])

    def test_canary_days_before_promotion_do_not_count_toward_live(self):
        for i, day in enumerate(days(5)):
            self.record(self.state, day, 10)
            arena.evaluate_transitions(self.state, day)
        self.record(self.state, days(5)[-1], 20)
        arena.evaluate_transitions(self.state, days(5)[-1])
        self.assertEqual(self.state["candidates"]["c1"]["status"], "canary")
        self.record(self.state, days(6)[-1], 20)
        self.assertEqual(arena.evaluate_transitions(self.state, days(6)[-1]), [])

    def test_auto_rollback_on_trailing_three_day_excess(self):
        for day in days(5):
            self.record(self.state, day, 20)
        arena.evaluate_transitions(self.state, days(5)[-1])
        for day, excess in zip(days(8)[5:], (-50, -50, -50)):
            self.record(self.state, day, excess)
            events = arena.evaluate_transitions(self.state, day)
        self.assertEqual(events[-1]["to"], "rolled_back")
        self.assertIn("trailing_3_day_excess", events[-1]["reasons"])
        self.assertEqual(self.state["candidates"]["c1"]["status"], "rolled_back")
        self.assertEqual(arena.evaluate_transitions(self.state, days(8)[-1]), [])

    def test_auto_rollback_on_drawdown_breach(self):
        for mode in ("latest", "max"):
            with self.subTest(mode=mode):
                state = arena.load_arena_state(Path("nonexistent"))
                for day in days(5):
                    self.record(state, day, 20)
                arena.evaluate_transitions(state, days(5)[-1])
                self.record(state, days(6)[-1], 10, dd=100, baseline_dd=100)
                if mode == "max":
                    self.record(state, days(6)[-1], 10, dd=100, baseline_dd=100)
                    # Replacing today's evidence removes the latest breach;
                    # the prior day's 200 bps worsening must still break the circuit.
                    self.record(state, days(5)[-1], 20, dd=300, baseline_dd=100)
                else:
                    self.record(state, days(6)[-1], 10, dd=300, baseline_dd=100)
                events = arena.evaluate_transitions(state, days(6)[-1])
                self.assertEqual(events[0]["to"], "rolled_back")
                self.assertIn("max_drawdown_worsening", events[0]["reasons"])

    def test_canary_uses_cumulative_stage_excess_not_a_moving_window(self):
        for day in days(5):
            self.record(self.state, day, 20)
        arena.evaluate_transitions(self.state, days(5)[-1])
        # Five additional days are required, but a bad first canary day must
        # not disappear from the stage's cumulative evidence.
        values = (-60, 20, 20, 20, 20)
        events = []
        for day, value in zip(days(10)[5:], values):
            self.record(self.state, day, value)
            events = arena.evaluate_transitions(self.state, day)
        self.assertEqual(events, [])
        self.assertEqual(self.state["candidates"]["c1"]["status"], "canary")

    def test_sync_writes_state_and_leaderboard_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "trials").mkdir()
            trial = {"candidate_id": "c1", "policy": POLICY, "days": [
                {"day": day, "return_bps": [0, 20], "max_drawdown_bps": [100, 100],
                 "fills": [0, 2]} for day in days(5)]}
            path = root / "trials" / "c1.json"
            path.write_text(json.dumps(trial), encoding="utf-8")
            result = arena.sync_arena_from_trials(root, days(5)[-1])
            self.assertEqual(result["candidates"][0]["status"], "canary")
            state_path = root / "arena" / "state.json"
            board_path = root / "arena" / "leaderboard.json"
            self.assertTrue(state_path.is_file())
            self.assertTrue(board_path.is_file())
            before = state_path.read_bytes()
            arena.sync_arena_from_trials(root, days(5)[-1])
            self.assertEqual(state_path.read_bytes(), before)
            self.assertEqual(json.loads(board_path.read_text(encoding="utf-8")), result)

    def test_sync_replays_history_in_order_and_cuts_off_late_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "trials").mkdir()
            trial = {"candidate_id": "c1", "policy": POLICY, "days": [
                {"day": day, "return_bps": [0, 20], "max_drawdown_bps": [100, 100]}
                for day in days(10)]}
            (root / "trials" / "c1.json").write_text(json.dumps(trial), encoding="utf-8")
            board = arena.sync_arena_from_trials(root, days(10)[-1])
            self.assertEqual(board["candidates"][0]["status"], "live")
            self.assertEqual(board["candidates"][0]["days"], 10)
            self.assertEqual(len(json.loads((root / "arena" / "state.json").read_text())[
                "transitions"]), 2)

    def test_invalid_trial_rows_are_not_fabricated_into_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "trials").mkdir()
            trial = {"candidate_id": "c1", "policy": POLICY, "days": [
                {"day": days(1)[0], "return_bps": [0]},
                {"day": days(1)[0], "return_bps": [0, float("nan")]},
                {"day": "not-a-day", "return_bps": [0, 10]},
            ]}
            (root / "trials" / "bad.json").write_text(json.dumps(trial), encoding="utf-8")
            board = arena.sync_arena_from_trials(root, days(1)[0])
            self.assertEqual(board["candidates"], [])
            self.assertTrue((root / "arena" / "state.json").is_file())


if __name__ == "__main__":
    unittest.main()
