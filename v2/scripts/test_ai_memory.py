#!/usr/bin/env python3
"""Offline tests for the observer's self-measured track record.

The rules under test: a wrong block must be counted as a cost, a name sealed at
its ceiling must not be counted at all, a thin sample must not be reported as if
it were evidence, only a closed session may be scored, and a stock's move must
be compared against the market over the same window.
"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ai_memory  # noqa: E402

SCHEMA = """
CREATE TABLE round(round_id TEXT PRIMARY KEY, regime TEXT, finished_at TEXT);
CREATE TABLE quote_snapshot(round_id TEXT, symbol TEXT, price_cents INTEGER,
                            limit_up_cents INTEGER);
CREATE TABLE ai_observation(round_id TEXT, application_json TEXT);
"""

# A round that ran to its close. The scheduler's last in-session round is 14:57
# for a 15:00 close, and the guard is 14:50.
CLOSE_STAMP = "2026-11-20T14:57:00+08:00"
INTRADAY_STAMP = "2026-11-20T10:30:00+08:00"


@contextlib.contextmanager
def ledger(root: Path):
    """A temporary ledger that is closed before the directory is removed.

    On Windows an open SQLite handle keeps the file locked and the temp-dir
    cleanup fails with WinError 32.
    """
    db = make_db(root)
    try:
        yield db
    finally:
        db.close()


def make_db(root: Path) -> sqlite3.Connection:
    db = sqlite3.connect(root / "ledger.sqlite3")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def observe(db, round_id, regime, blocked, buys=(), *, stamp=INTRADAY_STAMP):
    db.execute("INSERT INTO round VALUES(?,?,?)", (round_id, regime, stamp))
    db.execute("INSERT INTO ai_observation VALUES(?,?)", (round_id, json.dumps({
        "accepted": True, "entry_delta": 6, "bias": -6,
        "blocked_symbols": list(blocked),
        "active_suggestions": [{"symbol": s, "side": "buy"} for s in buys],
    })))


def quote(db, round_id, symbol, price, limit_up=None):
    db.execute("INSERT INTO quote_snapshot VALUES(?,?,?,?)",
               (round_id, symbol, price, limit_up))


def close_round(db, day, regime="risk_off"):
    """The day's closing round: its stamp is what marks the session as closed."""
    close = f"{day}-145700"
    db.execute("INSERT INTO round VALUES(?,?,?)", (close, regime, CLOSE_STAMP))
    return close


class TrackRecordTests(unittest.TestCase):
    def test_ai_owned_fills_only_count_changed_signal_sides(self):
        with tempfile.TemporaryDirectory() as tmp, ledger(Path(tmp)) as db:
            day = "2026-11-20"
            round_id = f"{day}-103000"
            observe(db, round_id, "risk_off", [])
            quote(db, round_id, "600000.SH", 1000)
            quote(db, close_round(db, day), "600000.SH", 1000)
            baseline = {
                "compared": 10,
                "side_changed": 3,
                "fills": [
                    {"side": "buy", "without_ai": "buy"},
                    {"side": "sell", "without_ai": "hold"},
                    {"side": "buy", "without_ai": "blocked"},
                    {"side": "sell"},
                ],
            }
            db.execute("UPDATE ai_observation SET application_json=? WHERE round_id=?", (
                json.dumps({"accepted": True, "signal_baseline": baseline}), round_id,
            ))
            comparison = ai_memory.collect(db)["side_changed_baseline"]
            self.assertEqual(comparison["sides_changed"], 3)
            self.assertEqual(comparison["ai_owned_fills"], 2)

    def test_a_block_that_later_rose_is_recorded_as_a_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with ledger(root) as db:
                day = "2026-11-20"
                for i in range(25):
                    rid = f"{day}-{i:04d}"
                    observe(db, rid, "risk_off", ["600000.SH"])
                    quote(db, rid, "600000.SH", 1000)
                close = close_round(db, day)
                quote(db, close, "600000.SH", 1010)
                db.commit()
                card = ai_memory.scorecard(ai_memory.collect(db))
                blocked = card["by_regime"]["risk_off"]["blocked_symbols"]
                self.assertEqual(blocked["cases"], 25)
                self.assertEqual(blocked["mean_bps"], 100)
                self.assertGreater(blocked["mean_bps"], 0, "blocking a riser costs money")

    def test_a_name_sealed_at_its_ceiling_is_not_a_missed_gain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with ledger(root) as db:
                day = "2026-11-20"
                for i in range(25):
                    rid = f"{day}-{i:04d}"
                    observe(db, rid, "mixed", ["600001.SH"])
                    quote(db, rid, "600001.SH", 1100, limit_up=1100)  # sealed
                close = close_round(db, day, "mixed")
                quote(db, close, "600001.SH", 1100)
                db.commit()
                card = ai_memory.scorecard(ai_memory.collect(db))
                self.assertNotIn("mixed", card["by_regime"],
                                 "nothing buyable was given up, so nothing is reported")

    def test_a_thin_sample_is_omitted_rather_than_averaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with ledger(root) as db:
                day = "2026-11-20"
                for i in range(3):
                    rid = f"{day}-{i:04d}"
                    observe(db, rid, "risk_on", ["600002.SH"], buys=["600002.SH"])
                    quote(db, rid, "600002.SH", 1000)
                close = close_round(db, day, "risk_on")
                quote(db, close, "600002.SH", 900)
                db.commit()
                card = ai_memory.scorecard(ai_memory.collect(db))
                self.assertNotIn("risk_on", card["by_regime"])

    def test_attach_is_a_no_op_without_a_card(self):
        import live_ai
        digest = {"sample_count": 1}
        self.assertEqual(live_ai.attach_track_record(digest, None), {"sample_count": 1})
        self.assertNotIn("own_track_record", digest)
        card = {"by_regime": {"risk_off": {"blocked_symbols": {"mean_bps": 26}}}}
        out = live_ai.attach_track_record({}, card)
        self.assertIs(out["own_track_record"], card)

    def test_a_card_with_no_scored_regime_is_not_sent(self):
        # "sessions: 0, by_regime: {}" only invited the model to narrate its own
        # emptiness and hedge; no evidence is better than an empty verdict.
        import live_ai
        digest = {"sample_count": 1}
        live_ai.attach_track_record(
            digest, {"sessions": 0, "skipped_sessions": 7, "by_regime": {}})
        self.assertNotIn("own_track_record", digest)


class TradePostMortemTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = make_db(Path(self.tmp.name))
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE trade(
                id INTEGER PRIMARY KEY AUTOINCREMENT, round_id TEXT NOT NULL,
                slot TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
                price_cents INTEGER NOT NULL, reason TEXT NOT NULL,
                UNIQUE(round_id, slot, symbol, side));
            CREATE TABLE decision(
                round_id TEXT NOT NULL, slot TEXT NOT NULL, symbol TEXT NOT NULL,
                factors_json TEXT NOT NULL, score INTEGER NOT NULL,
                threshold INTEGER NOT NULL, side TEXT NOT NULL,
                blocked_reason TEXT, ai_bias INTEGER NOT NULL,
                ai_confidence INTEGER NOT NULL, ai_applied INTEGER NOT NULL,
                note TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY(round_id, slot, symbol));
        """)

    def day(self, day, close_price=1000, *, closed=True):
        db = self.db
        rid = day + "-145700"
        db.execute("INSERT INTO round VALUES(?,?,?)", (rid, "mixed",
                   CLOSE_STAMP if closed else "2026-11-20T10:30:00+08:00"))
        quote(db, rid, "600000.SH", close_price)
        return rid

    def trade(self, day, side, reason, state=None, *, slot="steady", price=1000):
        db = self.db
        rid = day + "-103000"
        db.execute("INSERT OR IGNORE INTO round VALUES(?,?,?)", (rid, "mixed", INTRADAY_STAMP))
        db.execute("INSERT OR IGNORE INTO quote_snapshot VALUES(?,?,?,?)",
                   (rid, "600000.SH", price, None))
        db.execute("INSERT INTO trade(round_id,slot,symbol,side,price_cents,reason) "
                   "VALUES(?,?,?,?,?,?)", (rid, slot, "600000.SH", side, price, reason))
        # Ledgers persist closing rounds after intraday rounds. Build the same
        # row order so the observer's 'last persisted round' close guard applies.
        close_rows = db.execute(
            "SELECT round_id, regime, finished_at FROM round "
            "WHERE round_id GLOB '*-145700'").fetchall()
        for close in close_rows:
            db.execute("DELETE FROM round WHERE round_id=?", (close["round_id"],))
            db.execute("INSERT INTO round VALUES(?,?,?)", tuple(close))
        if state is not None:
            db.execute("INSERT INTO decision VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (rid, slot, "600000.SH", json.dumps({"main_force_state": state}),
                        80, 100, side, None, 0, 80, 0, "", "2026-11-20T10:30:00+08:00"))

    def test_buy_tags_and_t_plus_one_preferred_to_same_day_close(self):
        self.day("2026-11-20", 800)
        self.day("2026-11-23", 900)
        self.trade("2026-11-20", "buy", "rule_buy", "distribution", slot="a")
        self.trade("2026-11-20", "buy", "rule_buy", "accumulation", slot="b")
        self.trade("2026-11-20", "buy", "rule_buy", {}, slot="c")
        self.db.commit()
        rows = {r["slot"]: r for r in ai_memory.collect(self.db)["trades"]}
        self.assertEqual(rows["a"]["post_mortem"], "bought_distribution_top")
        self.assertEqual(rows["a"]["reference_day"], "2026-11-23")
        self.assertEqual(rows["a"]["post_move_bps"], -1000)
        self.assertEqual(rows["b"]["post_mortem"], "bought_distribution_top")
        self.assertEqual(rows["b"]["main_force_state"], "accumulation")
        self.assertEqual(rows["c"]["main_force_state"], "unknown")

    def test_all_sell_tags_and_same_session_fallback(self):
        self.day("2026-11-20", 1030)
        for slot, reason in (("a", "ai_force_sell"), ("b", "score_exit"),
                             ("c", "rotation"), ("d", "hard_stop"),
                             ("e", "partial_take_profit")):
            self.trade("2026-11-20", "sell", reason, "washout", slot=slot)
        self.trade("2026-11-20", "sell", "hard_stop", "washout", slot="f")
        self.db.commit()
        rows = {r["slot"]: r for r in ai_memory.collect(self.db)["trades"]}
        for slot in "abc":
            self.assertEqual(rows[slot]["post_mortem"], "sold_washout_bottom")
        self.assertEqual(rows["d"]["post_mortem"], "normal_exit")
        self.assertEqual(rows["e"]["post_mortem"], "locked_profit")
        self.assertEqual(rows["f"]["post_mortem"], "normal_exit")
        self.assertEqual(rows["a"]["reference_window"], "same_session_close")
        self.assertEqual(rows["a"]["reference_day"], "2026-11-20")

    def test_good_risk_cut_and_missing_prices_do_not_invent_moves(self):
        self.day("2026-11-20", 800)
        self.trade("2026-11-20", "sell", "stop_loss", "neutral")
        self.db.execute("DELETE FROM quote_snapshot WHERE round_id LIKE '%-145600'")
        self.db.commit()
        rows = ai_memory.collect(self.db)["trades"]
        self.assertEqual(rows[0]["post_mortem"], "good_risk_cut")
        self.db.execute("INSERT INTO trade(round_id,slot,symbol,side,price_cents,reason) "
                        "VALUES(?,?,?,?,?,?)", ("2026-11-20-103000", "missing", "000001.SZ",
                                              "buy", 1000, "rule_buy"))
        self.db.commit()
        rows = ai_memory.collect(self.db)["trades"]
        missing = next(r for r in rows if r["slot"] == "missing")
        self.assertIsNone(missing["post_move_bps"])
        self.assertEqual(missing["post_mortem"], "normal_entry")
        self.assertEqual(missing["reference_window"], "no_close_available")

    def test_unclosed_and_skipped_sessions_never_supply_a_reference(self):
        self.day("2026-11-20", 800)
        self.day("2026-11-23", 900, closed=False)
        self.trade("2026-11-20", "buy", "rule_buy", "accumulation")
        self.db.commit()
        memory = ai_memory.collect(self.db)
        self.assertEqual(memory["trades"][0]["reference_day"], "2026-11-20")
        self.assertEqual(memory["trades"][0]["post_move_bps"], -2000)

    def test_scorecard_groups_by_main_force_without_changing_existing_fields(self):
        self.day("2026-11-20", 980)
        self.trade("2026-11-20", "buy", "rule_buy", "distribution", slot="a")
        self.trade("2026-11-20", "sell", "hard_stop", "washout", slot="b")
        self.trade("2026-11-20", "sell", "stop_loss", "neutral", slot="c")
        self.trade("2026-11-20", "buy", "rule_buy", None, slot="d")
        self.db.commit()
        memory = ai_memory.collect(self.db)
        card = ai_memory.scorecard(memory)
        self.assertEqual(set(memory) - {"trades"}, {
            "days", "blocked", "buys", "rounds", "skipped_sessions", "baseline",
            "side_changed_baseline"})
        group = card["by_main_force"]
        self.assertEqual(group["distribution"]["trades"], 1)
        self.assertEqual(group["distribution"]["buys"], 1)
        self.assertEqual(group["distribution"]["mean_post_move_bps"], -200)
        self.assertEqual(group["washout"]["sells"], 1)
        self.assertEqual(group["washout"]["post_mortem_counts"], {"good_risk_cut": 1})
        self.assertEqual(group["neutral"]["post_mortem_counts"], {"good_risk_cut": 1})
        self.assertEqual(group["unknown"]["buys"], 1)
        self.assertIn("by_regime", card)
        self.assertNotIn("by_main_force", ai_memory.scorecard({**memory, "trades": []}))

    def test_scorecard_separates_buy_and_sell_post_move_means(self):
        trades = [{"main_force_state": state, "side": side, "post_move_bps": move,
                   "post_mortem": "normal_entry" if side == "buy" else "normal_exit"}
                  for state, side, move in (
                      ("markup", "buy", 201), ("markup", "buy", 202),
                      ("markup", "sell", 0), ("markup", "sell", -201),
                      ("markup", "buy", None), ("markup", "sell", None),
                      ("accumulation", "buy", 200), ("accumulation", "sell", None),
                      ("distribution", "sell", -200),
                  )]
        card = ai_memory.scorecard({
            "days": [], "blocked": [], "buys": [], "rounds": [], "trades": trades,
        })
        group = card["by_main_force"]
        self.assertEqual(group["markup"]["mean_post_move_bps"], 50)
        self.assertEqual(group["markup"]["buy_mean_post_move_bps"], 201)
        self.assertEqual(group["markup"]["sell_mean_post_move_bps"], -101)
        self.assertEqual(group["accumulation"]["buy_mean_post_move_bps"], 200)
        self.assertIsNone(group["accumulation"]["sell_mean_post_move_bps"])
        self.assertIsNone(group["distribution"]["buy_mean_post_move_bps"])
        self.assertEqual(group["distribution"]["sell_mean_post_move_bps"], -200)

    def test_old_ledger_without_trade_tables_remains_compatible(self):
        with tempfile.TemporaryDirectory() as tmp, ledger(Path(tmp)) as db:
            quote(db, close_round(db, "2026-11-20"), "600000.SH", 1000)
            db.commit()
            memory = ai_memory.collect(db)
            self.assertEqual(memory["trades"], [])
            self.assertEqual(memory["days"], ["2026-11-20"])


class ClosedSessionTests(unittest.TestCase):
    """A session that stopped at 10:30 leaves a midday price, not a close."""

    def build(self, db, *, close_stamp):
        day = "2026-11-20"
        for i in range(25):
            rid = f"{day}-{i:04d}"
            observe(db, rid, "mixed", ["600000.SH"])
            quote(db, rid, "600000.SH", 1000)
        close = f"{day}-145700"
        db.execute("INSERT INTO round VALUES(?,?,?)", (close, "mixed", close_stamp))
        quote(db, close, "600000.SH", 1010)
        db.commit()
        return day

    def test_a_session_that_never_reached_its_close_is_not_scored(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                self.build(db, close_stamp="2026-11-20T10:30:00+08:00")
                memory = ai_memory.collect(db)
                self.assertEqual(memory["blocked"], [],
                                 "an unfinished session yields no scored call")
                self.assertEqual(memory["skipped_sessions"][0]["reason"],
                                 "session_not_closed")
                card = ai_memory.scorecard(memory)
                self.assertEqual(card["by_regime"], {})
                self.assertEqual(card["sessions"], 0)
                self.assertEqual(card["skipped_sessions"], 1)

    def test_a_session_whose_close_time_cannot_be_read_is_not_scored(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                self.build(db, close_stamp="")
                memory = ai_memory.collect(db)
                self.assertEqual(memory["blocked"], [])
                self.assertEqual(memory["skipped_sessions"][0]["reason"],
                                 "close_time_unparseable")

    def test_a_closed_session_is_scored_and_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                self.build(db, close_stamp=CLOSE_STAMP)
                card = ai_memory.scorecard(ai_memory.collect(db))
                self.assertEqual(card["sessions"], 1)
                self.assertEqual(card["skipped_sessions"], 0)
                self.assertTrue(card["closed_sessions_only"])
                self.assertEqual(
                    card["by_regime"]["mixed"]["blocked_symbols"]["cases"], 25)

    def test_a_utc_close_stamp_is_judged_in_shanghai_time(self):
        # The ledger writes ``finished_at`` in UTC: 06:57+00:00 is 14:57 in
        # Shanghai, well past the 14:50 close guard. Comparing the raw UTC
        # clock against 14:50 skipped every session and handed the observer an
        # empty track record for a week.
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                self.build(db, close_stamp="2026-11-20T06:57:00+00:00")
                card = ai_memory.scorecard(ai_memory.collect(db))
                self.assertEqual(card["sessions"], 1)
                self.assertEqual(card["skipped_sessions"], 0)
                self.assertIn("mixed", card["by_regime"])

    def test_a_utc_stamp_before_the_close_is_still_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                self.build(db, close_stamp="2026-11-20T03:00:00+00:00")  # 11:00 CST
                card = ai_memory.scorecard(ai_memory.collect(db))
                self.assertEqual(card["sessions"], 0)
                self.assertEqual(card["skipped_sessions"], 1)


class SameWindowTests(unittest.TestCase):
    """The stock's move and its benchmark must cover the same stretch of time."""

    def test_the_benchmark_is_measured_from_the_same_round_as_the_call(self):
        # The market doubles between the open and the close, so an
        # opening-to-close median would report a huge negative excess for a name
        # that simply rose with its benchmark from the entry round.
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                day = "2026-11-20"
                for i in range(25):
                    rid = f"{day}-{i:04d}"
                    observe(db, rid, "risk_on", ["600000.SH"])
                    # the blocked name sits flat at 1000 from 10:30 on
                    quote(db, rid, "600000.SH", 1000)
                    # the rest of the market is also flat from 10:30 on
                    quote(db, rid, "000001.SZ", 2000)
                close = close_round(db, day, "risk_on")
                quote(db, close, "600000.SH", 1010)   # +100 bps over the window
                quote(db, close, "000001.SZ", 2020)   # +100 bps over the window
                db.commit()
                case = ai_memory.collect(db)["blocked"][0]
                self.assertEqual(case["move_bps"], 100)
                self.assertEqual(case["baseline_bps"], 100,
                                 "the median must be the same-window move")
                self.assertEqual(case["excess_bps"], 0)
                card = ai_memory.scorecard(ai_memory.collect(db))
                blocked = card["by_regime"]["risk_on"]["blocked_symbols"]
                self.assertEqual(blocked["excess_bps"], 0,
                                 "matching the market is not alpha")

    def test_excess_is_positive_only_when_the_name_beats_the_same_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                day = "2026-11-20"
                for i in range(25):
                    rid = f"{day}-{i:04d}"
                    observe(db, rid, "risk_on", ["600000.SH"])
                    quote(db, rid, "600000.SH", 1000)
                    # A market of five names, four of which rise 100 bps: the
                    # median is the market, not the blocked name's own move.
                    for j, symbol in enumerate(("000001.SZ", "000002.SZ",
                                                "000004.SZ", "000005.SZ")):
                        quote(db, rid, symbol, 1000)
                close = close_round(db, day, "risk_on")
                quote(db, close, "600000.SH", 1030)   # +300 bps
                for symbol in ("000001.SZ", "000002.SZ", "000004.SZ", "000005.SZ"):
                    quote(db, close, symbol, 1010)    # +100 bps median
                db.commit()
                case = ai_memory.collect(db)["blocked"][0]
                self.assertEqual(case["window"],
                                 {"from_round": f"{day}-0000", "to_round": close})
                self.assertEqual(case["baseline_bps"], 100)
                self.assertEqual(case["excess_bps"], 200)
                card = ai_memory.scorecard(ai_memory.collect(db))
                self.assertEqual(
                    card["by_regime"]["risk_on"]["blocked_symbols"]["excess_bps"], 200)

    def test_a_mid_session_call_is_not_scored_against_an_opening_baseline(self):
        # Same numbers as the previous test, but the call is made at 13:00 when
        # both names already doubled. An open-to-close baseline would report a
        # ~-9000 bps excess for a name that simply tracked its market.
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                day = "2026-11-20"
                open_rid = f"{day}-093000"
                db.execute("INSERT INTO round VALUES(?,?,?)",
                           (open_rid, "risk_on", "2026-11-20T09:30:00+08:00"))
                quote(db, open_rid, "600000.SH", 1000)
                quote(db, open_rid, "000001.SZ", 1000)
                for i in range(25):
                    rid = f"{day}-13{i:04d}"
                    observe(db, rid, "risk_on", ["600000.SH"],
                            stamp="2026-11-20T13:05:00+08:00")
                    quote(db, rid, "600000.SH", 2000)
                    quote(db, rid, "000001.SZ", 2000)
                close = close_round(db, day, "risk_on")
                quote(db, close, "600000.SH", 2020)
                quote(db, close, "000001.SZ", 2020)
                db.commit()
                case = ai_memory.collect(db)["blocked"][0]
                self.assertEqual(case["move_bps"], 100)
                self.assertEqual(case["excess_bps"], 0,
                                 "no phantom alpha from a mismatched window")


class NonExecutableTests(unittest.TestCase):
    """A counterfactual that could not have been traded must be labelled."""

    def test_a_sealed_name_is_carried_but_labelled_non_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                day = "2026-11-20"
                for i in range(25):
                    rid = f"{day}-{i:04d}"
                    observe(db, rid, "mixed", ["600001.SH"])
                    quote(db, rid, "600001.SH", 1100, limit_up=1100)
                close = close_round(db, day, "mixed")
                quote(db, close, "600001.SH", 1210)
                db.commit()
                memory = ai_memory.collect(db)
                case = memory["blocked"][0]
                self.assertFalse(case["executable"])
                self.assertEqual(case["non_executable_reason"], "sealed_at_limit_up")
                self.assertIsNone(case["excess_bps"],
                                  "a sealed name has no tradeable counterfactual")

    def test_a_named_buy_without_a_tradable_quote_is_labelled_and_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                day = "2026-11-20"
                for i in range(25):
                    rid = f"{day}-{i:04d}"
                    observe(db, rid, "mixed", [], buys=["600003.SH"])
                    quote(db, rid, "000001.SZ", 1000)     # benchmark only
                close = close_round(db, day, "mixed")
                quote(db, close, "000001.SZ", 1010)
                db.commit()
                memory = ai_memory.collect(db)
                case = memory["buys"][0]
                self.assertFalse(case["executable"])
                self.assertEqual(case["non_executable_reason"], "no_tradable_quote")
                self.assertIsNone(case["move_bps"])
                card = ai_memory.scorecard(memory)
                self.assertIsNone(card["by_regime"]["mixed"]["named_buys"],
                                  "an unexecutable buy cannot become an average")

    def test_non_executable_cases_are_reported_but_do_not_shift_the_average(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ledger(Path(tmp)) as db:
                day = "2026-11-20"
                for i in range(25):
                    rid = f"{day}-{i:04d}"
                    observe(db, rid, "mixed", ["600000.SH", "600001.SH"])
                    quote(db, rid, "600000.SH", 1000)
                    quote(db, rid, "600001.SH", 1100, limit_up=1100)
                close = close_round(db, day, "mixed")
                quote(db, close, "600000.SH", 1010)
                quote(db, close, "600001.SH", 1210)   # would be +1000 if counted
                db.commit()
                card = ai_memory.scorecard(ai_memory.collect(db))
                blocked = card["by_regime"]["mixed"]["blocked_symbols"]
                self.assertEqual(blocked["cases"], 25, "only the tradeable name counts")
                self.assertEqual(blocked["non_executable"], 25)
                self.assertEqual(blocked["mean_bps"], 100,
                                 "the sealed name would have doubled this average")
                self.assertEqual(blocked["excess_cases"], 25)


if __name__ == "__main__":
    unittest.main()
