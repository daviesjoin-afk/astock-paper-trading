from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date, timedelta
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

import intraday_evolution as evolution


class RoundIdBoundsTests(unittest.TestCase):
    def test_export_keeps_recovery_precision_and_accepts_old_quote_schema(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE round(round_id, started_at, finished_at, quote_count);
                CREATE TABLE quote_snapshot(round_id, symbol, name, price_cents, prev_close_cents,
                    open_cents, high_cents, low_cents, limit_up_cents, limit_down_cents, volume, amount);
                CREATE TABLE ai_observation(round_id, model, raw_advice);
                INSERT INTO round VALUES('2026-12-01-093000','start','2026-12-01T01:30:00+00:00',1);
                INSERT INTO round VALUES('2026-12-01-093003','start','2026-12-01T09:29:59+08:00',1);
                INSERT INTO quote_snapshot(round_id,symbol,price_cents,volume,amount)
                    VALUES('2026-12-01-093000','600000.SH',1000,100,100250);
            """)
            old = io.StringIO()
            with patch.object(evolution.feed, "load_history", return_value={}):
                evolution.export(db, "2026-12-01", "2026-12-01", Path("unused"), old)
                exported = json.loads(old.getvalue())
                self.assertEqual(exported["round_id"], "2026-12-01-093000")
                self.assertIsNone(exported["quotes"][0]["volume_recovery_bps"])
                db.execute("ALTER TABLE quote_snapshot ADD COLUMN volume_recovery_bps INTEGER")
                db.execute("UPDATE quote_snapshot SET volume_recovery_bps=61")
                new = io.StringIO()
                evolution.export(db, "2026-12-01", "2026-12-01", Path("unused"), new)
                self.assertEqual(json.loads(new.getvalue())["quotes"][0]["volume_recovery_bps"], 61)

    def test_bounds_are_inclusive_by_day_and_handle_year_transition(self):
        self.assertEqual(evolution.round_id_bounds('2026-12-31'),
                         ('2026-12-31-', '2027-01-01-'))
        self.assertEqual(evolution.round_id_bounds('2026-11-25', '2026-11-27'),
                         ('2026-11-25-', '2026-11-28-'))

    def test_bounds_reject_reversed_date_range(self):
        with self.assertRaises(ValueError):
            evolution.round_id_bounds('2026-11-27', '2026-11-25')

    def test_close_account_preserves_last_inserted_snapshot_order(self):
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE round(round_id TEXT PRIMARY KEY, account_json TEXT)')
        db.executemany('INSERT INTO round VALUES (?, ?)', [
            ('2026-11-26-145709', '{"account":"previous-1"}'),
            ('2026-11-26-090000', '{"account":"previous-2"}'),
            ('2026-11-27-150000', '{"account":"close-1"}'),
            ('2026-11-27-090000', '{"account":"close-2"}'),
            ('2026-11-28-093000', '{"account":"next-day"}'),
        ])
        self.assertEqual(evolution.close_account(db, '2026-11-27'), {'account': 'close-2'})
        self.assertEqual(evolution.close_account(db, '2026-11-27', previous=True),
                         {'account': 'previous-2'})
        db.close()


class OpportunityObservationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE round(
                round_id TEXT PRIMARY KEY, regime TEXT NOT NULL
            );
            CREATE TABLE decision(
                round_id TEXT NOT NULL, slot TEXT NOT NULL, symbol TEXT NOT NULL,
                score INTEGER NOT NULL, threshold INTEGER NOT NULL, side TEXT NOT NULL,
                blocked_reason TEXT,
                PRIMARY KEY(round_id, slot, symbol)
            );
            CREATE TABLE quote_snapshot(
                round_id TEXT NOT NULL, symbol TEXT NOT NULL, price_cents INTEGER NOT NULL,
                PRIMARY KEY(round_id, symbol)
            );
            CREATE TABLE trade(
                id INTEGER PRIMARY KEY AUTOINCREMENT, round_id TEXT NOT NULL,
                slot TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
                UNIQUE(round_id, slot, symbol, side)
            );
            CREATE INDEX decision_by_round ON decision(round_id);
            CREATE INDEX decision_by_symbol ON decision(symbol, round_id);
        """)

    def tearDown(self):
        self.db.close()

    def round(self, round_id, regime='risk_on'):
        self.db.execute("INSERT INTO round VALUES (?,?)", (round_id, regime))

    def decision(self, round_id, symbol, *, slot='steady', side='buy',
                 score=80, threshold=100, blocked_reason=None):
        self.db.execute(
            "INSERT INTO decision VALUES (?,?,?,?,?,?,?)",
            (round_id, slot, symbol, score, threshold, side, blocked_reason),
        )

    def quote(self, round_id, symbol, price_cents):
        self.db.execute(
            "INSERT INTO quote_snapshot VALUES (?,?,?)",
            (round_id, symbol, price_cents),
        )

    def observations(self, day='2026-11-26', closing_id='2026-11-26-150000'):
        return evolution.opportunity_observations(self.db, day, closing_id)

    def test_multi_round_recurrence_uses_only_the_first_observation(self):
        self.round('2026-11-25-145959')
        self.round('2026-11-26-100000')
        self.round('2026-11-26-110000')
        self.round('2026-11-26-150000')
        self.decision('2026-11-25-145959', 'A')
        self.decision('2026-11-26-100000', 'A')
        self.decision('2026-11-26-110000', 'A')
        self.decision('2026-11-26-150000', 'A')
        self.quote('2026-11-25-145959', 'A', 900)
        self.quote('2026-11-26-100000', 'A', 1000)
        self.quote('2026-11-26-110000', 'A', 1100)
        self.quote('2026-11-26-150000', 'A', 1200)

        result = self.observations()

        bucket = result['buckets']['buy_without_fill']
        self.assertEqual(bucket['observations'], 1)
        observation = bucket['weakest_examples'][0]
        self.assertEqual(observation['round_id'], '2026-11-26-100000')
        self.assertEqual(observation['observed_price'], 1000)
        self.assertEqual(observation['closing_price'], 1200)
        self.assertEqual(observation['mark_move_bps'], 2000)

    def test_same_slot_symbol_reason_is_one_partition_but_reason_splits_it(self):
        self.round('2026-11-26-100000')
        self.round('2026-11-26-110000')
        self.round('2026-11-26-150000')
        self.decision('2026-11-26-100000', 'A')
        self.decision('2026-11-26-110000', 'A', blocked_reason='ai_blocked')
        self.decision('2026-11-26-150000', 'A')
        for round_id, price in (
                ('2026-11-26-100000', 1000),
                ('2026-11-26-110000', 1050),
                ('2026-11-26-150000', 1200)):
            self.quote(round_id, 'A', price)

        result = self.observations()

        self.assertEqual(sorted(result['buckets']), ['ai_blocked', 'buy_without_fill'])
        self.assertEqual(result['buckets']['buy_without_fill']['observations'], 1)
        self.assertEqual(result['buckets']['ai_blocked']['observations'], 1)
        self.assertEqual(
            result['buckets']['buy_without_fill']['weakest_examples'][0]['round_id'],
            '2026-11-26-100000',
        )

    def test_chase_guard_outcomes_count_up_and_down_without_counting_fills(self):
        opening = '2026-11-26-100000'
        following = '2026-11-26-110000'
        closing = '2026-11-26-150000'
        for round_id in (opening, following, closing):
            self.round(round_id)

        reason = 'bull_trap_divergence'
        for symbol, score, close_price in (
                ('FELL', 103, 970), ('ROSE', 100, 1080),
                ('BELOW_THRESHOLD', 99, 850), ('FILLED', 125, 750)):
            self.decision(opening, symbol, side='hold', score=score, blocked_reason=reason)
            self.quote(opening, symbol, 1000)
            self.quote(closing, symbol, close_price)
        self.decision(following, 'FELL', side='hold', score=103, blocked_reason=reason)
        self.quote(following, 'FELL', 1100)
        self.db.execute('INSERT INTO trade(round_id,slot,symbol,side) VALUES(?,?,?,?)',
                        (opening, 'steady', 'FILLED', 'buy'))

        result = self.observations()
        bucket = result['buckets'][reason]
        self.assertEqual((bucket['observations'], bucket['up'], bucket['down']), (2, 1, 1))
        self.assertEqual(bucket['mean_mark_move_bps'], 250.0)
        self.assertEqual(bucket['weakest_examples'][0]['observed_price'], 1000)
        self.assertFalse(result['executable_returns'])

    def test_closing_price_is_joined_after_selecting_the_first_observation(self):
        self.round('2026-11-26-100000')
        self.round('2026-11-26-150000')
        self.decision('2026-11-26-100000', 'A')
        self.decision('2026-11-26-150000', 'A')
        self.quote('2026-11-26-100000', 'A', 1000)
        self.quote('2026-11-26-150000', 'A', 1250)

        result = self.observations()

        observation = result['buckets']['buy_without_fill']['weakest_examples'][0]
        self.assertEqual(observation['round_id'], '2026-11-26-100000')
        self.assertEqual(observation['observed_price'], 1000)
        self.assertEqual(observation['closing_price'], 1250)
        self.assertEqual(observation['mark_move_bps'], 2500)

    def test_empty_observation_results_are_an_empty_bucket_map(self):
        self.assertEqual(self.observations()['buckets'], {})
        self.round('2026-11-26-100000')
        self.round('2026-11-26-150000')
        self.decision('2026-11-26-100000', 'A', threshold=0)
        self.quote('2026-11-26-100000', 'A', 1000)
        self.quote('2026-11-26-150000', 'A', 1200)
        self.assertEqual(self.observations()['buckets'], {})


class VetoCalibrationTests(unittest.TestCase):
    friday = '2026-11-20'
    monday = '2026-11-23'
    tuesday = '2026-11-24'

    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE round(round_id PRIMARY KEY, regime, quote_count, trade_count,
                started_at, finished_at, account_json);
            CREATE TABLE trade(id, round_id, slot, symbol, side, quantity, price_cents,
                fee_cents, reason);
            CREATE TABLE decision(round_id, slot, symbol, score, threshold, side, blocked_reason,
                reached_threshold INTEGER NOT NULL);
            CREATE INDEX decision_by_round ON decision(round_id);
            CREATE TABLE quote_snapshot(round_id, symbol, price_cents, name, prev_close_cents,
                open_cents, high_cents, low_cents, limit_up_cents, limit_down_cents, volume, amount,
                PRIMARY KEY(round_id, symbol));
            CREATE TABLE ai_observation(round_id, application_json, model, raw_advice);
            CREATE TABLE evolution(day, accepted);
        ''')
        self.round('2026-11-19', '150000', {})

    def round(self, day, clock, prices, *, stamp=None):
        round_id = f'{day}-{clock}'
        captured = f'{day}T{clock[:2]}:{clock[2:4]}:{clock[4:]}+08:00'
        account = json.dumps({'positions': [], 'equity_cents': 1_000_000})
        self.db.execute('INSERT INTO round VALUES (?,?,?,?,?,?,?)',
                        (round_id, 'mixed', len(prices), 0, captured, stamp or captured, account))
        self.db.executemany('INSERT INTO quote_snapshot(round_id,symbol,price_cents) VALUES(?,?,?)',
                            [(round_id, symbol, price) for symbol, price in prices.items()])
        return round_id

    def block(self, round_id, symbol, *, slot='steady', reason='ai_blocked', reached_threshold=1):
        score = 100 if reached_threshold else 40
        self.db.execute('INSERT INTO decision VALUES (?,?,?,?,?,?,?,?)',
                        (round_id, slot, symbol, score, 100, 'hold', reason, reached_threshold))

    @staticmethod
    def summary(*moves):
        return evolution.summarize_veto_calibration({'forward_bps': move} for move in moves)

    def test_posture_uses_both_excess_counts_and_mean_with_a_five_case_floor(self):
        for moves, expected in (
            ((200, 200, 200, -50, -50), 'too_strict'),
            ((-200, -200, -200, 175, 175), 'effective'),
            ((150, 150, 150, -50, -50), 'balanced'),
            ((-50, -50, -50, 150, 150), 'balanced'),
            ((300, 300, 0, -50, -50), 'balanced'),
            ((500, 500, 500, 500, None), 'insufficient_data'),
        ):
            with self.subTest(moves=moves):
                self.assertEqual(self.summary(*moves)['suggested_veto_posture'], expected)
        neutral = self.summary(-49.9, 0, 149.9)
        self.assertEqual(neutral['veto_neutral_count'], 3)
        self.assertIsNone(neutral['veto_precision_bps'])
        self.assertIsNone(self.summary(None)['veto_avg_forward_bps'])
        self.assertEqual(self.summary(-50, -50, 150)['veto_precision_bps'], 6667)

    def test_review_uses_first_veto_across_slots_and_only_real_later_closes(self):
        opening = self.round(self.friday, '100000', {'A': 10000, 'B': 10000, 'C': 10000, 'OTHER': 1000})
        later = self.round(self.friday, '110000', {'A': 11000, 'D': 12000, 'E': 2000})
        self.block(later, 'A')  # decision insertion order is not round order
        for symbol in 'ABCD':
            self.block(opening, symbol)
        self.block(opening, 'A', slot='aggressive')
        self.block(opening, 'OTHER', reason='bull_trap_divergence')
        self.block(later, 'D')  # no price at the first veto; cannot use the second
        self.block(later, 'E')
        close = self.round(self.friday, '150000', {'A': 9950, 'B': 10150, 'C': 10080,
                                                   'D': 13000, 'AT_CLOSE': 11000},
                           stamp=self.friday + 'T07:00:00+00:00')
        self.block(close, 'AT_CLOSE')
        self.round(self.friday, '150100', {'A': 8000, 'E': 1900}, stamp=self.friday + 'T14:54:59+08:00')

        result = evolution.review(evolution.collect(self.db, self.friday), [], model_on=False)
        calibration = result['veto_calibration']
        self.assertEqual({key: value for key, value in calibration.items() if key != 'cases'},
                         self.summary(-50, 150, 80))
        self.assertEqual((calibration['measured_count'], calibration['veto_saved_count'],
                          calibration['veto_missed_gain_count'], calibration['veto_neutral_count']), (3, 1, 1, 1))
        self.assertEqual(calibration['veto_precision_bps'], 5000)
        self.assertEqual(calibration['veto_avg_forward_bps'], 60)
        cases = {case['symbol']: case for case in calibration['cases']}
        self.assertEqual(set(cases), {'A', 'B', 'C', 'D', 'AT_CLOSE', 'E'})
        self.assertEqual((cases['A']['blocked_round_id'], cases['A']['blocked_price_cents']), (opening, 10000))
        self.assertEqual([cases[s]['outcome'] for s in 'ABC'], ['saved', 'missed_gain', 'neutral'])
        self.assertIsNone(cases['D']['blocked_price_cents'])
        self.assertTrue(all(cases[s]['forward_bps'] is None for s in ('D', 'E', 'AT_CLOSE')))
        self.assertIn('opportunities', result['evidence'])

    def test_live_review_measures_the_1457_close_without_using_earlier_quotes(self):
        before_window = self.round(self.friday, '145459', {'A': 1000, 'NO_CLOSE': 1000})
        self.block(before_window, 'A')
        self.block(before_window, 'NO_CLOSE')
        cutoff = self.round(self.friday, '145500', {'A': 1010, 'LATE_BLOCK': 1000})
        self.block(cutoff, 'LATE_BLOCK')
        self.round(self.friday, '145700', {'A': 1040, 'LATE_BLOCK': 1100})

        with TemporaryDirectory() as directory:
            root = Path(directory)
            result = evolution.collect(self.db, self.friday, root=root,
                                       history=root / 'history-closes.json', holidays=set())

        calibration = result['veto_calibration']
        self.assertEqual(calibration['measured_count'], 1)
        cases = {case['symbol']: case for case in calibration['cases']}
        self.assertEqual((cases['A']['forward_day'], cases['A']['forward_price_cents']),
                         (self.friday, 1040))
        self.assertIsNone(cases['NO_CLOSE']['forward_price_cents'])
        self.assertIsNone(cases['LATE_BLOCK']['forward_price_cents'])

    def test_archived_close_takes_precedence_over_the_late_round_fallback(self):
        opening = self.round(self.friday, '100000', {'A': 1000, 'B': 1000})
        self.block(opening, 'A')
        self.block(opening, 'B')
        self.round(self.friday, '145700', {'A': 960})

        with TemporaryDirectory() as directory:
            root = Path(directory)
            initial = evolution.collect(self.db, self.friday, root=root, holidays=set())
            self.assertEqual(initial['veto_calibration']['measured_count'], 1)
            evolution.write_json(root / evolution.live_ai.VETO_TRACK_RECORD_NAME, initial['track_record'])

            archive = root / 'rounds' / f'{self.friday}.jsonl.gz'
            archive.parent.mkdir()
            with gzip.open(archive, 'wt', encoding='utf-8') as stream:
                for hour, symbol, price in (('14:57', 'B', 980), ('14:55', 'B', 950),
                                            ('15:00', 'A', 1040)):
                    stream.write(json.dumps({'quote_time': f'{self.friday}T{hour}:00+08:00',
                                             'quotes': [{'symbol': symbol, 'price_cents': price}]}) + '\n')
            refreshed = evolution.collect(self.db, self.friday, root=root, holidays=set())

        self.assertEqual({case['symbol']: case['forward_price_cents']
                          for case in refreshed['veto_calibration']['cases']}, {'A': 1040, 'B': 980})

    def test_vetoes_below_the_buy_threshold_do_not_count_even_if_the_stock_rises(self):
        opening = self.round(self.friday, '100000', {'A': 1000, 'B': 1000})
        self.block(opening, 'A', reached_threshold=0)
        self.block(opening, 'B')
        self.round(self.friday, '150000', {'A': 1200, 'B': 980})

        calibration = evolution.collect(self.db, self.friday, holidays=set())['veto_calibration']

        self.assertEqual([case['symbol'] for case in calibration['cases']], ['B'])
        self.assertEqual(calibration['measured_count'], 1)
        self.assertEqual(calibration['veto_missed_gain_count'], 0)

    def test_retrospective_review_uses_next_session_not_next_available_symbol(self):
        friday = self.round(self.friday, '100000', {'A': 1000, 'B': 1000})
        self.block(friday, 'A')
        self.block(friday, 'B')
        self.round(self.friday, '150000', {'A': 990, 'B': 990})
        self.round(self.monday, '150000', {'A': 1020})
        self.round(self.tuesday, '150000', {'B': 1100})
        cases = evolution.collect(self.db, self.friday)['veto_calibration']['cases']
        self.assertEqual([(case['symbol'], case['forward_day'], case['forward_bps']) for case in cases],
                         [('A', self.monday, 200), ('B', self.friday, -100)])

    def test_daily_rollup_refreshes_horizons_and_only_sends_summary_to_next_day(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            history = root / 'history-closes.json'
            record_path = root / evolution.live_ai.VETO_TRACK_RECORD_NAME
            friday = self.round(self.friday, '100000', {'A': 1000, 'B': 1000})
            for symbol in 'AB':
                self.block(friday, symbol)
            self.round(self.friday, '150000', {'A': 990, 'B': 990})
            monday = self.round(self.monday, '100000', {'A': 1000})
            self.block(monday, 'A')
            self.round(self.monday, '145800', {'A': 700})
            self.round(self.tuesday, '150000', {'OTHER': 1000})
            self.db.executemany('INSERT INTO evolution VALUES (?,0)',
                                [(self.friday,), (self.monday,), (self.tuesday,)])
            # A retained round archive can have the closing print even when
            # the live quote snapshot no longer supplies it.
            archive = root / 'rounds' / f'{self.monday}.jsonl.gz'
            archive.parent.mkdir()
            with gzip.open(archive, 'wt', encoding='utf-8') as handle:
                handle.write(json.dumps({'quote_time': self.monday + 'T15:00:00+08:00',
                                         'quotes': [{'symbol': 'B', 'price_cents': 1025}]}) + '\n')
            evolution.write_json(history, {'through_day': self.monday, 'days': 2,
                                           'per_symbol': {'A': [1400, 1020]}})

            friday_review = evolution.daily(self.db, root, self.friday, history, model_on=False)
            self.assertEqual(friday_review['veto_calibration']['veto_saved_count'], 2)
            self.assertEqual(friday_review['veto_calibration']['veto_avg_forward_bps'], -100)
            monday_review = evolution.daily(self.db, root, self.monday, history, model_on=False)
            self.assertEqual(monday_review['veto_calibration']['veto_avg_forward_bps'], 200)
            self.assertEqual(json.loads((root / 'reviews' / f'{self.monday}.json').read_text(encoding='utf-8')),
                             monday_review)
            expected = self.summary(200, 250, 200)
            self.assertEqual(json.loads(record_path.read_text(encoding='utf-8'))['veto_calibration'], expected)

            card = {'by_regime': {}}
            with patch.dict(os.environ, {'ASTOCK_VETO_TRACK_RECORD': str(record_path)}):
                same_day = {'quote_time': self.monday + 'T14:00:00+08:00'}
                self.assertNotIn('own_track_record', evolution.live_ai.attach_track_record(same_day, card))
                digest = evolution.live_ai.attach_track_record({'quote_time': self.tuesday + 'T01:30:00Z'}, card)
                payload = json.loads(evolution.live_ai.digest_messages('test', digest)[1]['content'])
                self.assertEqual(payload['stable']['own_track_record'], {**card, 'veto_calibration': expected})
                self.assertEqual(card, {'by_regime': {}})

            evolution.write_json(history, {'through_day': self.tuesday, 'days': 2, 'per_symbol': {}})
            evolution.daily(self.db, root, self.tuesday, history, model_on=False)
            self.assertEqual(json.loads(record_path.read_text(encoding='utf-8'))['veto_calibration'], expected)


class BinaryLineageTests(unittest.TestCase):
    """A build change normally ends a trial's sample. A declared continuation
    is the one exception, and every rejection path is pinned here.

    The rule being relaxed is not cosmetic: a trial's `days` are paired
    replays, and mixing rows produced by two different binaries would let the
    statistic compare builds instead of policies. The relaxation is therefore
    narrow on purpose -- it accepts a claim only when the claim names both of
    the binaries actually present.
    """

    def setUp(self):
        self._dir = TemporaryDirectory()
        self.root = Path(self._dir.name)
        self.old = 'a' * 64
        self.new = 'b' * 64
        self.digest = 'c' * 64

    def tearDown(self):
        self._dir.cleanup()

    def write(self, **overrides):
        entry = {'from_sha256': self.old, 'to_sha256': self.new,
                 'replay_digest': self.digest, 'archive': '2026-11-27',
                 'policy': {'kind': 'weak_entry_buffer', 'points': 5},
                 'declared_on': '2026-11-30'}
        entry.update(overrides)
        (self.root / evolution.LINEAGE_FILE).write_text(
            json.dumps({'continuations': [entry]}), encoding='utf-8')
        return entry

    def test_a_matching_declaration_is_returned(self):
        self.write()
        found = evolution.resolve_binary_lineage(
            self.root, recorded_sha256=self.old, current_sha256=self.new)
        self.assertIsNotNone(found)
        self.assertEqual(found['replay_digest'], self.digest)

    def test_no_declaration_file_means_no_continuation(self):
        self.assertIsNone(evolution.resolve_binary_lineage(
            self.root, recorded_sha256=self.old, current_sha256=self.new))

    def test_a_malformed_file_fails_closed(self):
        (self.root / evolution.LINEAGE_FILE).write_text('{not json', encoding='utf-8')
        self.assertIsNone(evolution.resolve_binary_lineage(
            self.root, recorded_sha256=self.old, current_sha256=self.new))
        (self.root / evolution.LINEAGE_FILE).write_text('[]', encoding='utf-8')
        self.assertIsNone(evolution.resolve_binary_lineage(
            self.root, recorded_sha256=self.old, current_sha256=self.new))

    def test_a_declaration_for_a_different_pair_does_not_apply(self):
        # The record names a build this host is not running. Accepting it would
        # extend a trial across a build nobody compared.
        self.write(to_sha256='d' * 64)
        self.assertIsNone(evolution.resolve_binary_lineage(
            self.root, recorded_sha256=self.old, current_sha256=self.new))
        self.write()
        self.assertIsNone(evolution.resolve_binary_lineage(
            self.root, recorded_sha256='e' * 64, current_sha256=self.new))

    def test_a_declaration_without_a_replay_digest_is_ignored(self):
        # The digest is what makes the claim auditable. Without it the entry is
        # an assertion, and an assertion is exactly what this gate refuses.
        for broken in (None, '', 'short', 'z' * 64, 12345):
            with self.subTest(replay_digest=broken):
                self.write(replay_digest=broken)
                self.assertIsNone(evolution.resolve_binary_lineage(
                    self.root, recorded_sha256=self.old, current_sha256=self.new))

    def test_an_unchanged_binary_needs_no_declaration(self):
        # Same build: no lineage question is asked at all, so this must not
        # report a continuation just because some entry happens to parse.
        self.write()
        self.assertIsNone(evolution.resolve_binary_lineage(
            self.root, recorded_sha256=self.old, current_sha256=self.old))


class CloseReviewTests(unittest.TestCase):
    def test_t_plus_one_attribution_separates_same_symbol_reentry(self):
        previous = {'equity_cents': 20000, 'positions': [
            {'slot': 'steady', 'symbol': 'A', 'quantity': 100, 'market_value_cents': 10000}]}
        closing = {'equity_cents': 19100, 'positions': [
            {'slot': 'steady', 'symbol': 'A', 'quantity': 100, 'market_value_cents': 9400}]}
        fills = [{'slot': 'steady', 'symbol': 'A', 'side': 'sell', 'quantity': 100,
                  'price_cents': 95, 'fee_cents': 100},
                 {'slot': 'steady', 'symbol': 'A', 'side': 'buy', 'quantity': 100,
                  'price_cents': 93, 'fee_cents': 400}]
        result = evolution.attribution(previous, closing, fills)
        self.assertEqual(result['daily_change_cents'], -900)
        self.assertEqual(result['carry_contribution_cents'], -600)
        self.assertEqual(result['opened_contribution_cents'], -300)
        with self.assertRaisesRegex(ValueError, 'does not reconcile'):
            evolution.attribution(previous, {**closing, 'equity_cents': 19000}, fills)

    def test_model_cannot_invent_evidence_or_set_live_strategy(self):
        item = {'mechanism': '比较弱市同输入的两本账', 'evidence': ['pnl'],
                'policy': {'kind': 'weak_entry_buffer', 'points': 5}}
        reply = {'summary': '新仓亏损', 'counterevidence': '部分错失机会后来上涨', 'candidates': [item]}
        first = evolution.validated_review(reply, {'pnl'}, '2026-11-20')
        self.assertEqual(first, evolution.validated_review(reply, {'pnl'}, '2026-11-20'))
        self.assertEqual(first['candidates'][0]['formed_on'], '2026-11-20')
        bad = [{'evidence': ['previous']}, {'policy': {'kind': 'strong_entry_relief', 'points': True}},
               {'policy': {'kind': 'weak_entry_buffer', 'points': 16}}, {'activate': True}]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(ValueError):
                evolution.validated_review({**reply, 'candidates': [{**item, **change}]}, {'pnl'}, '2026-11-20')

    def test_same_day_gain_is_excluded_and_small_positive_sample_is_blocked(self):
        replay = {'formed_on': '2026-11-20', 'policy': {'kind': 'weak_entry_pause'},
                  'fill_timing': 'next_executable_snapshot', 'days': [
                      {'day': '2026-11-20', 'return_bps': [-500, 0], 'covered_buckets': 80},
                      {'day': '2026-11-23', 'return_bps': [-30, 4], 'covered_buckets': 80}]}
        x = evolution.evaluate(replay, expected_bps=25, pilot_stdev_bps=100)
        self.assertEqual(x['forward_days'], 1)
        self.assertEqual(x['mean_paired_bps'], 34)
        self.assertEqual(x['status'], 'blocked')
        self.assertIsNone(x['ci95'])

    def test_days_the_policy_could_not_move_are_not_counted_as_evidence(self):
        """A weak-entry policy cannot act on a risk_on day, so that day is not a test.

        Observed on the live book: a `weak_entry_buffer` trial formed 2026-11-26
        replayed 2026-11-27 identically on both arms, because that session had
        zero risk_off rounds. Counting it toward `required_days` would let a
        trial "collect" for months without ever testing the policy, and the
        reason would read "not enough days yet" when the truth is "this policy
        does not fit this market".
        """
        flat = [{'day': (date(2026, 11, 24) + timedelta(days=offset)).isoformat(),
                 'return_bps': [12.5, 12.5], 'covered_buckets': 80}
                for offset in range(1, 25)]
        replay = {'formed_on': '2026-11-23', 'policy': {'kind': 'weak_entry_buffer', 'points': 5},
                  'fill_timing': 'next_executable_snapshot', 'days': flat}
        verdict = evolution.evaluate(replay, expected_bps=25, pilot_stdev_bps=100)
        self.assertEqual(verdict['forward_days'], 0)
        self.assertEqual(verdict['flat_forward_days'], 24)
        self.assertEqual(verdict['status'], 'blocked')
        self.assertIn('insufficient_forward_days', verdict['reasons'])
        self.assertIn('no_eligible_forward_days', verdict['reasons'],
                      'a policy that never fires must say so, not ask for more time')
        self.assertEqual(len(verdict['flat_day_examples']), 5)

    def test_days_that_moved_still_count_and_clear_the_gate(self):
        days = [{'day': (date(2026, 11, 24) + timedelta(days=offset)).isoformat(),
                 'return_bps': [10, 40 + offset % 4], 'covered_buckets': 80}
                for offset in range(1, 25)]
        # A couple of flat days must not poison a sample that did move.
        days[3]['return_bps'] = [7, 7]
        replay = {'formed_on': '2026-11-23', 'policy': {'kind': 'weak_entry_buffer', 'points': 5},
                  'fill_timing': 'next_executable_snapshot', 'days': days}
        verdict = evolution.evaluate(replay, expected_bps=25, pilot_stdev_bps=100)
        self.assertEqual(verdict['forward_days'], 23)
        self.assertEqual(verdict['flat_forward_days'], 1)
        self.assertNotIn('no_eligible_forward_days', verdict['reasons'])
        self.assertIn(verdict['status'], ('blocked', 'requires_independent_audit'))

    def test_incomplete_forward_days_are_skipped_not_fatal(self):
        start = date(2026, 1, 1)
        days = []
        for offset in range(1, 31):
            stamp = start + timedelta(days=offset)
            days.append({'day': stamp.isoformat(), 'return_bps': [1, 48 + offset % 3],
                         'covered_buckets': 80})
        days[14] = {'day': days[14]['day'], 'return_bps': [900, -900],
                    'covered_buckets': 75}
        replay = {'formed_on': start.isoformat(), 'policy': {'kind': 'weak_entry_pause'},
                  'fill_timing': 'next_executable_snapshot', 'days': days}
        result = evolution.evaluate(replay, expected_bps=50, pilot_stdev_bps=60)
        self.assertEqual(result['forward_days'], 29)
        self.assertEqual(result['skipped_incomplete_days'], [
            {'day': days[14]['day'], 'covered_buckets': 75,
             'required_buckets': 76},
        ])
        self.assertNotIn('incomplete_forward_sessions', result['reasons'])
        self.assertEqual(result['status'], 'requires_independent_audit')

    def test_the_declared_spread_sets_the_horizon_until_the_tape_replaces_it(self):
        """The 139-day horizon came from a spread nobody measured.

        100 bps of paired spread against a 25 bps effect demands
        ((2.10+0.84)*100/25)^2 = 139 effective days. Those two numbers are CLI
        defaults, not measurements, and the trials on the live host all ran
        with them untouched. Below `MIN_CALIBRATION_DAYS` the prior must still
        govern, because a spread estimated from a handful of days is itself
        mostly noise.
        """
        start = date(2026, 1, 1)
        days = [{'day': (start + timedelta(days=i)).isoformat(),
                 'return_bps': [10, 10 + delta], 'covered_buckets': 80}
                for i, delta in enumerate([5, -4, 6, -5], start=1)]
        replay = {'formed_on': start.isoformat(),
                  'policy': {'kind': 'weak_entry_buffer', 'points': 5},
                  'fill_timing': 'next_executable_snapshot', 'days': days}
        verdict = evolution.evaluate(replay, expected_bps=25, pilot_stdev_bps=100)
        self.assertEqual(verdict['forward_days'], 4)
        self.assertEqual(verdict['required_days'], 139,
                         'four days is not enough to plan against')
        self.assertIn('insufficient_forward_days', verdict['reasons'])

    def test_an_observed_tighter_spread_shortens_the_horizon(self):
        """Once five effective days exist, a quieter tape means fewer days.

        This is the whole point: the formula still targets 80% power and a 95%
        interval, but it stops budgeting for ±100 bps of noise when the paired
        differences are moving by ±5.
        """
        start = date(2026, 1, 1)
        deltas = [5.2, -4.8, 6.1, -5.5, 4.9]
        days = [{'day': (start + timedelta(days=i)).isoformat(),
                 'return_bps': [10, 10 + delta], 'covered_buckets': 80}
                for i, delta in enumerate(deltas, start=1)]
        replay = {'formed_on': start.isoformat(),
                  'policy': {'kind': 'weak_entry_buffer', 'points': 5},
                  'fill_timing': 'next_executable_snapshot', 'days': days}
        verdict = evolution.evaluate(replay, expected_bps=25, pilot_stdev_bps=100)
        self.assertEqual(verdict['forward_days'], 5)
        self.assertEqual(verdict['required_days'], evolution.MIN_EFFECTIVE_DAYS)
        self.assertLess(verdict['required_days'], 139)

    def test_required_days_is_frozen_after_five_effective_days(self):
        start = date(2026, 1, 1)
        days = [{'day': (start + timedelta(days=i)).isoformat(),
                 'return_bps': [10, 10 + delta], 'covered_buckets': 80}
                for i, delta in enumerate([5, -4, 6, -5, 4, 500], start=1)]
        replay = {'formed_on': start.isoformat(), 'policy': {'kind': 'weak_entry_pause'},
                  'fill_timing': 'next_executable_snapshot', 'days': days[:5]}
        first = evolution.evaluate(replay, expected_bps=25, pilot_stdev_bps=100)
        sixth = evolution.evaluate({**replay, 'days': days}, expected_bps=25, pilot_stdev_bps=100)

        self.assertEqual((first['forward_days'], sixth['forward_days']), (5, 6))
        self.assertEqual(first['required_days'], evolution.MIN_EFFECTIVE_DAYS)
        self.assertEqual(sixth['required_days'], first['required_days'])
        self.assertNotEqual(sixth['mean_paired_bps'], first['mean_paired_bps'])

    def test_a_noisier_tape_never_lowers_the_bar(self):
        """Calibration may only shrink the horizon, never inflate the evidence.

        If the observed spread exceeds the declared prior, the prior wins. A
        trial whose differences are huge must still wait for a large sample;
        otherwise the same arithmetic that speeds up a quiet policy would let a
        volatile one call five wild days significant.
        """
        start = date(2026, 1, 1)
        deltas = [80, -90, 110, -70, 95]
        days = [{'day': (start + timedelta(days=i)).isoformat(),
                 'return_bps': [10, 10 + delta], 'covered_buckets': 80}
                for i, delta in enumerate(deltas, start=1)]
        replay = {'formed_on': start.isoformat(),
                  'policy': {'kind': 'weak_entry_buffer', 'points': 5},
                  'fill_timing': 'next_executable_snapshot', 'days': days}
        verdict = evolution.evaluate(replay, expected_bps=25, pilot_stdev_bps=100)
        self.assertGreater(verdict['required_days'], evolution.MIN_EFFECTIVE_DAYS)
        self.assertEqual(verdict['status'], 'blocked')
        self.assertIsNone(verdict['ci95'], 'five noisy days must not produce an interval')

    def test_a_short_shared_outage_still_qualifies_at_95_percent_coverage(self):
        start = date(2026, 1, 1)
        days = [{'day': (start + timedelta(days=i)).isoformat(),
                 'return_bps': [1, 48 + i % 3],
                 'covered_buckets': 76 if i == 1 else 80}
                for i in range(1, 31)]
        replay = {'formed_on': start.isoformat(), 'policy': {'kind': 'weak_entry_pause'},
                  'fill_timing': 'next_executable_snapshot', 'days': days}
        result = evolution.evaluate(replay, expected_bps=50, pilot_stdev_bps=60)
        self.assertEqual(result['forward_days'], 30)
        self.assertEqual(result['required_covered_buckets'], 76)
        self.assertEqual(result['skipped_incomplete_days'], [])

    def test_positive_pairings_only_qualify_for_independent_audit(self):
        start = date(2026, 1, 1)
        days = [{'day': (start + timedelta(days=i)).isoformat(), 'return_bps': [1, 48+i%3], 'covered_buckets': 80}
                for i in range(1, 31)]
        replay = {'formed_on': start.isoformat(), 'policy': {'kind': 'weak_entry_pause'},
                  'fill_timing': 'next_executable_snapshot', 'days': days}
        result = evolution.evaluate(replay, expected_bps=50, pilot_stdev_bps=60)
        self.assertGreater(result['ci95'][0], 0)
        self.assertEqual(result['status'], 'requires_independent_audit')
        reason = evolution.evaluate({**replay, 'diagnostic': True}, expected_bps=50, pilot_stdev_bps=60)
        self.assertIn('diagnostic_replay', reason['reasons'])

    def test_daily_freezes_successful_review_and_appends_trial_feedback(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            evolution.write_json(root/'trials'/'older.json', {'formed_on': '2026-11-19',
                                 'evaluated_through': '2026-11-20', 'status': 'blocked', 'days': [1]})
            db = Mock()
            db.execute.return_value.fetchall.return_value = [(0,)]
            with patch.object(evolution, 'collect', return_value={'day': '2026-11-20'}), \
                 patch.object(evolution, 'export') as export, \
                 patch.object(evolution, 'review', return_value={'model_review_status': 'complete'}) as review:
                for _ in range(2):
                    evolution.daily(db, root, '2026-11-20', root/'unused.json', model_on=True)
                export.assert_called_once()
                review.assert_called_once_with({'day': '2026-11-20'},
                    [{'formed_on': '2026-11-19', 'evaluated_through': '2026-11-20', 'status': 'blocked'}],
                    model_on=True)
                self.assertTrue((root/'rounds'/'2026-11-20.jsonl.gz').is_file())

    def test_daily_syncs_the_arena_after_advancing_trials(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            policy = {'kind': 'weak_entry_buffer', 'points': 5}
            evolution.write_json(root/'trials'/'candidate.json', {
                'candidate_id': 'c1', 'policy': policy, 'days': [
                    {'day': f'2026-11-{day:02d}', 'return_bps': [0, 20],
                     'max_drawdown_bps': [100, 100], 'fills': [0, 2]}
                    for day in range(16, 21)]})
            db = Mock()
            db.execute.return_value.fetchall.return_value = [(0,)]
            with patch.object(evolution, 'collect', return_value={'day': '2026-11-20'}), \
                 patch.object(evolution, 'export'), \
                 patch.object(evolution, 'advance_trials') as advance, \
                 patch.object(evolution, 'review', return_value={'model_review_status': 'complete'}), \
                 patch.object(evolution.shadow_arena, 'sync_arena_from_trials',
                              wraps=evolution.shadow_arena.sync_arena_from_trials) as sync:
                evolution.daily(db, root, '2026-11-20', root/'unused.json',
                                model_on=True, replay_command=['replay'])
            advance.assert_called_once()
            sync.assert_called_once_with(root, '2026-11-20')
            leaderboard = json.loads((root/'arena'/'leaderboard.json').read_text())
            self.assertEqual(leaderboard['candidates'][0]['status'], 'canary')
            self.assertEqual(leaderboard['candidates'][0]['allocation_bps'], 2000)

    def test_arena_sync_failure_is_structured_and_never_breaks_review(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            db = Mock()
            db.execute.return_value.fetchall.return_value = [(0,)]
            stderr = io.StringIO()
            with patch.object(evolution, 'collect', return_value={'day': '2026-11-20'}), \
                 patch.object(evolution, 'export'), \
                 patch.object(evolution, 'advance_trials'), \
                 patch.object(evolution.shadow_arena, 'sync_arena_from_trials',
                              side_effect=ValueError('broken paired evidence')), \
                 patch.object(evolution, 'review', return_value={'model_review_status': 'complete'}) as review, \
                 redirect_stderr(stderr):
                result = evolution.daily(db, root, '2026-11-20', root/'unused.json',
                                         model_on=True, replay_command=['replay'])
            review.assert_called_once()
            self.assertEqual(result['model_review_status'], 'complete')
            event = json.loads(stderr.getvalue())
            self.assertEqual(event['event'], 'arena_sync_failed')
            self.assertEqual(event['day'], '2026-11-20')
            self.assertEqual(event['message'], 'broken paired evidence')

    def test_daily_releases_ledger_snapshot_before_replay_and_review(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory) / 'evolution'
            database_path = Path(directory) / 'ledger.sqlite3'
            setup = sqlite3.connect(database_path)
            setup.execute('PRAGMA journal_mode=WAL')
            setup.execute('CREATE TABLE evolution(day TEXT, accepted INTEGER)')
            setup.execute('INSERT INTO evolution VALUES (?, ?)', ('2026-11-20', 0))
            setup.commit()
            setup.close()
            db = evolution.read_ledger(database_path)
            observed = []

            def assert_released(*args, **kwargs):
                writer = sqlite3.connect(database_path, timeout=1)
                try:
                    writer.execute('INSERT INTO evolution VALUES (?, ?)',
                                   ('2026-11-21', 0))
                    writer.commit()
                    checkpoint = writer.execute(
                        'PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                    observed.append((db.in_transaction, checkpoint[0]))
                finally:
                    writer.close()
                self.assertFalse(db.in_transaction)

            try:
                with patch.object(evolution, 'collect', return_value={'day': '2026-11-20'}), \
                     patch.object(evolution, 'export'), \
                     patch.object(evolution, 'advance_trials', side_effect=assert_released), \
                     patch.object(evolution, 'review', side_effect=lambda *args, **kwargs: {
                         'model_review_status': 'complete',
                     }) as review:
                    result = evolution.daily(
                        db, root, '2026-11-20', Path(directory) / 'unused.json',
                        model_on=True, replay_command=['replay'],
                    )

                self.assertEqual(observed, [(False, 0)])
                self.assertFalse(db.in_transaction)
                review.assert_called_once()
                self.assertEqual(result['model_review_status'], 'complete')
            finally:
                db.close()

    def test_review_command_closes_ledger_before_model_review(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            database_path = root / 'ledger.sqlite3'
            setup = sqlite3.connect(database_path)
            setup.execute('PRAGMA journal_mode=WAL')
            setup.execute('CREATE TABLE evolution(day TEXT, accepted INTEGER)')
            setup.execute('INSERT INTO evolution VALUES (?, ?)', ('2026-11-20', 0))
            setup.commit()
            setup.close()
            checkpoint_results = []

            def collect_from_ledger(db, day):
                db.execute('SELECT * FROM evolution').fetchall()
                return {'day': day}

            def review_after_ledger_close(evidence, feedback, *, model_on):
                writer = sqlite3.connect(database_path, timeout=1)
                try:
                    writer.execute('INSERT INTO evolution VALUES (?, ?)',
                                   ('2026-11-21', 0))
                    writer.commit()
                    checkpoint_results.append(
                        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone())
                finally:
                    writer.close()
                return {'model_review_status': 'complete'}

            output_path = root / 'review.json'
            with patch.object(evolution, 'collect', side_effect=collect_from_ledger), \
                 patch.object(evolution, 'review', side_effect=review_after_ledger_close):
                code = evolution.main([
                    'review', '--db', str(database_path), '--day', '2026-11-20',
                    '--out', str(output_path), '--ai',
                ])

            self.assertEqual(code, 0)
            self.assertEqual(checkpoint_results, [(0, 0, 0)])
            self.assertEqual(json.loads(output_path.read_text(encoding='utf-8')),
                             {'model_review_status': 'complete'})


class AdvanceTrialsTests(unittest.TestCase):
    """``advance_trials`` used to reference an undefined ``executable``, so the
    NameError aborted the close job even when there was nothing to advance — the
    review never ran and no trial was ever recorded."""

    def setUp(self):
        self.directory = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / 'rounds').mkdir()
        (self.root / 'reviews').mkdir()
        (self.root / 'trials').mkdir()
        self.binary = self.root / 'replay.bin'
        self.binary.write_bytes(b'replay-binary-v1')

    def review(self, formed_on, candidate_id='c1', policy=None):
        policy = policy or {'kind': 'weak_entry_buffer', 'points': 5}
        evolution.write_json(self.root / 'reviews' / f'{formed_on}.json', {
            'model_review_status': 'complete',
            'model_review': {'candidates': [
                {'mechanism': 'm', 'evidence': ['pnl'], 'policy': policy,
                 'candidate_id': candidate_id, 'formed_on': formed_on}]},
        })

    def archive(self, day):
        (self.root / 'rounds' / f'{day}.jsonl.gz').write_bytes(b'')

    def test_an_empty_candidate_set_returns_without_touching_anything(self):
        self.archive('2026-11-19')
        # No review at all: nothing to advance. This used to raise NameError.
        evolution.advance_trials(self.root, '2026-11-20', [str(self.binary), 'replay-intraday'],
                                 25, 100, replay_executable=self.binary)
        self.assertEqual(list((self.root / 'trials').glob('*.json')), [])

    def test_an_empty_candidate_set_returns_even_without_a_binary(self):
        evolution.advance_trials(self.root, '2026-11-20',
                                 [str(self.root / 'missing'), 'replay-intraday'],
                                 25, 100, replay_executable=self.root / 'missing')
        self.assertEqual(list((self.root / 'trials').glob('*.json')), [])

    def test_a_missing_replay_binary_is_a_clear_error_not_a_hash_of_nothing(self):
        self.review('2026-11-19')
        self.archive('2026-11-19')
        self.archive('2026-11-20')
        missing = self.root / 'absent-binary'
        with self.assertRaisesRegex(ValueError, 'replay executable does not exist'):
            evolution.advance_trials(self.root, '2026-11-20',
                                     [str(missing), 'replay-intraday'], 25, 100,
                                     replay_executable=missing)

    def test_a_trial_records_the_hash_of_the_passed_binary(self):
        import hashlib
        self.review('2026-11-19')
        self.archive('2026-11-19')
        self.archive('2026-11-20')
        recorded = {'status': 'collecting', 'reasons': ['insufficient_forward_days'],
                    'evaluated_through': '2026-11-20'}
        with patch.object(evolution, 'run_trial', return_value=dict(recorded)) as run:
            evolution.advance_trials(self.root, '2026-11-20',
                                     [str(self.binary), 'replay-intraday'], 25, 100,
                                     replay_executable=self.binary)
        self.assertEqual(run.call_count, 1)
        trial = evolution.json.loads(
            (self.root / 'trials' / 'c1.json').read_text(encoding='utf-8'))
        self.assertEqual(trial['binary_sha256'],
                         hashlib.sha256(b'replay-binary-v1').hexdigest())
        self.assertEqual(trial['status'], 'collecting')

    def test_a_new_trial_supersedes_the_latest_actual_blocked_trial(self):
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        self.review('2026-11-17', candidate_id='oldest', policy=policy)
        self.review('2026-11-18', candidate_id='untried', policy=policy)
        self.review('2026-11-19', candidate_id='recent', policy=policy)
        self.review('2026-11-20', candidate_id='new', policy=policy)
        for day in ('2026-11-17', '2026-11-18', '2026-11-19',
                    '2026-11-20', '2026-11-21'):
            self.archive(day)
        oldest_trial = {'candidate_id': 'oldest', 'status': 'blocked',
                     'evaluated_through': '2026-11-18',
                     'reasons': ['no_positive_95_percent_lower_bound']}
        recent_trial = {'candidate_id': 'recent', 'status': 'blocked',
                        'evaluated_through': '2026-11-20',
                        'reasons': ['replay_binary_changed_requires_review']}
        evolution.write_json(self.root / 'trials' / 'oldest.json', oldest_trial)
        evolution.write_json(self.root / 'trials' / 'recent.json', recent_trial)
        with patch.object(evolution, 'run_trial',
                          return_value={'status': 'collecting',
                                        'reasons': ['insufficient_forward_days']}) as run:
            evolution.advance_trials(self.root, '2026-11-21', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[2]['candidate_id'], 'new')
        successor = evolution.json.loads(
            (self.root / 'trials' / 'new.json').read_text(encoding='utf-8'))
        self.assertEqual(successor['supersedes_candidate_id'], 'recent')
        self.assertEqual(evolution.json.loads(
            (self.root / 'trials' / 'oldest.json').read_text(encoding='utf-8')), oldest_trial)
        self.assertEqual(evolution.json.loads(
            (self.root / 'trials' / 'recent.json').read_text(encoding='utf-8')), recent_trial)
        self.assertFalse((self.root / 'trials' / 'untried.json').exists())

    def test_two_new_candidates_start_from_the_latest(self):
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        self.review('2026-11-18', candidate_id='older', policy=policy)
        self.review('2026-11-19', candidate_id='latest', policy=policy)
        for day in ('2026-11-18', '2026-11-19', '2026-11-20'):
            self.archive(day)
        with patch.object(evolution, 'run_trial',
                          return_value={'status': 'collecting',
                                        'reasons': ['insufficient_forward_days']}) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[2]['candidate_id'], 'latest')
        trial = evolution.json.loads(
            (self.root / 'trials' / 'latest.json').read_text(encoding='utf-8'))
        self.assertNotIn('supersedes_candidate_id', trial)
        self.assertFalse((self.root / 'trials' / 'older.json').exists())

    def test_supersedes_skips_a_candidate_without_a_trial(self):
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        self.review('2026-11-17', candidate_id='blocked', policy=policy)
        self.review('2026-11-18', candidate_id='unknown', policy=policy)
        self.review('2026-11-19', candidate_id='latest', policy=policy)
        for day in ('2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20'):
            self.archive(day)
        blocked_trial = {'candidate_id': 'blocked', 'status': 'blocked',
                         'evaluated_through': '2026-11-18',
                         'reasons': ['no_positive_95_percent_lower_bound']}
        evolution.write_json(self.root / 'trials' / 'blocked.json', blocked_trial)
        with patch.object(evolution, 'run_trial',
                          return_value={'status': 'collecting',
                                        'reasons': ['insufficient_forward_days']}) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)
        self.assertEqual(run.call_args.args[2]['candidate_id'], 'latest')
        successor = evolution.json.loads(
            (self.root / 'trials' / 'latest.json').read_text(encoding='utf-8'))
        self.assertEqual(successor['supersedes_candidate_id'], 'blocked')
        self.assertFalse((self.root / 'trials' / 'unknown.json').exists())

    def test_a_terminal_latest_candidate_does_not_fall_back_to_an_older_candidate(self):
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        self.review('2026-11-18', candidate_id='older', policy=policy)
        self.review('2026-11-19', candidate_id='latest', policy=policy)
        for day in ('2026-11-18', '2026-11-19', '2026-11-20'):
            self.archive(day)
        latest_trial = {'candidate_id': 'latest', 'status': 'blocked',
                        'evaluated_through': '2026-11-20',
                        'reasons': ['no_positive_95_percent_lower_bound']}
        evolution.write_json(self.root / 'trials' / 'latest.json', latest_trial)
        with patch.object(evolution, 'run_trial') as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)
        run.assert_not_called()
        self.assertFalse((self.root / 'trials' / 'older.json').exists())
        self.assertEqual(evolution.json.loads(
            (self.root / 'trials' / 'latest.json').read_text(encoding='utf-8')), latest_trial)

    def test_an_unready_latest_candidate_waits_without_starting_an_older_one(self):
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        self.review('2026-11-17', candidate_id='blocked', policy=policy)
        self.review('2026-11-18', candidate_id='older', policy=policy)
        self.review('2026-11-19', candidate_id='latest', policy=policy)
        for day in ('2026-11-17', '2026-11-18', '2026-11-19'):
            self.archive(day)
        blocked_trial = {'candidate_id': 'blocked', 'status': 'blocked',
                         'evaluated_through': '2026-11-18',
                         'reasons': ['no_positive_95_percent_lower_bound']}
        evolution.write_json(self.root / 'trials' / 'blocked.json', blocked_trial)
        with patch.object(evolution, 'run_trial') as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)
        run.assert_not_called()
        self.assertEqual(evolution.json.loads(
            (self.root / 'trials' / 'blocked.json').read_text(encoding='utf-8')), blocked_trial)
        self.assertFalse((self.root / 'trials' / 'older.json').exists())
        self.assertFalse((self.root / 'trials' / 'latest.json').exists())

    def test_a_collecting_trial_keeps_freezing_the_existing_trial(self):
        import hashlib
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        self.review('2026-11-17', candidate_id='old', policy=policy)
        self.review('2026-11-18', candidate_id='new', policy=policy)
        self.review('2026-11-19', candidate_id='latest', policy=policy)
        for day in ('2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20'):
            self.archive(day)
        evolution.write_json(self.root / 'trials' / 'old.json', {
            'candidate_id': 'old', 'status': 'collecting',
            'evaluated_through': '2026-11-18',
            'binary_sha256': hashlib.sha256(self.binary.read_bytes()).hexdigest(),
            'formed_on': '2026-11-17', 'expected_bps': 25, 'pilot_stdev_bps': 100,
        })
        with patch.object(evolution, 'run_trial',
                          return_value={'status': 'collecting',
                                        'reasons': ['insufficient_forward_days']}) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[2]['candidate_id'], 'old')
        self.assertFalse((self.root / 'trials' / 'new.json').exists())
        self.assertFalse((self.root / 'trials' / 'latest.json').exists())

    def test_a_full_trial_day_rotates_to_the_policy_that_did_not_run(self):
        candidates = [
            {'mechanism': 'm', 'evidence': ['pnl'],
             'policy': {'kind': 'weak_entry_buffer', 'points': points},
             'candidate_id': f'c{points}', 'formed_on': '2026-11-18'}
            for points in range(1, 6)
        ]
        evolution.write_json(self.root / 'reviews' / '2026-11-18.json', {
            'model_review_status': 'complete',
            'model_review': {'candidates': candidates},
        })
        for day in ('2026-11-18', '2026-11-19', '2026-11-20', '2026-11-21'):
            self.archive(day)

        def fake_run(_root, _command, candidate, _archives, **kwargs):
            return {'candidate_id': candidate['candidate_id'],
                    'status': 'collecting', 'reasons': ['insufficient_forward_days'],
                    'evaluated_through': '2026-11-20',
                    'expected_bps': 25, 'pilot_stdev_bps': 100}

        with patch.object(evolution, 'run_trial', side_effect=fake_run) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)
            first = [call.args[2]['candidate_id'] for call in run.call_args_list]
            run.reset_mock()
            evolution.advance_trials(self.root, '2026-11-21', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)
            second = [call.args[2]['candidate_id'] for call in run.call_args_list]

        self.assertEqual(len(first), 4)
        self.assertEqual(len(second), 4)
        self.assertIn('c5', second)

    def test_multiple_collecting_trials_for_one_policy_fail_without_writing(self):
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        first_trial = {
            'candidate_id': 'first', 'status': 'collecting',
            'policy': policy, 'formed_on': '2026-11-18',
        }
        second_trial = {
            'candidate_id': 'second', 'status': 'collecting',
            'policy': policy, 'formed_on': '2026-11-19',
        }
        evolution.write_json(self.root / 'trials' / 'first.json', first_trial)
        evolution.write_json(self.root / 'trials' / 'second.json', second_trial)

        with patch.object(evolution, 'write_json') as write, \
             patch.object(evolution, 'run_trial') as run:
            with self.assertRaisesRegex(ValueError,
                                        'multiple collecting trials for one policy'):
                evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                         replay_executable=self.binary)

        write.assert_not_called()
        run.assert_not_called()
        self.assertEqual(evolution.json.loads(
            (self.root / 'trials' / 'first.json').read_text(encoding='utf-8')), first_trial)
        self.assertEqual(evolution.json.loads(
            (self.root / 'trials' / 'second.json').read_text(encoding='utf-8')), second_trial)

    def test_a_collecting_trial_resumes_without_its_review(self):
        import hashlib
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        formed_on = '2026-11-19'
        for day in ('2026-11-19', '2026-11-20'):
            self.archive(day)
        original = {
            'candidate_id': 'orphan', 'status': 'collecting',
            'policy': policy, 'formed_on': formed_on, 'evaluated_through': formed_on,
            'binary_sha256': hashlib.sha256(self.binary.read_bytes()).hexdigest(),
            'expected_bps': 25, 'pilot_stdev_bps': 100,
            'supersedes_candidate_id': 'previous',
        }
        evolution.write_json(self.root / 'trials' / 'orphan.json', original)
        recorded = {
            'status': 'collecting', 'reasons': ['insufficient_forward_days'],
            'evaluated_through': '2026-11-20', 'formed_on': formed_on, 'policy': policy,
        }
        with patch.object(evolution, 'run_trial', return_value=dict(recorded)) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)

        self.assertEqual(list((self.root / 'reviews').glob('*.json')), [])
        run.assert_called_once()
        candidate = run.call_args.args[2]
        self.assertEqual(candidate['candidate_id'], 'orphan')
        self.assertEqual(candidate['formed_on'], formed_on)
        self.assertEqual(candidate['policy'], policy)
        trial = evolution.json.loads(
            (self.root / 'trials' / 'orphan.json').read_text(encoding='utf-8'))
        self.assertEqual(trial['evaluated_through'], '2026-11-20')
        self.assertEqual(trial['supersedes_candidate_id'], 'previous')
        self.assertEqual(trial['status'], 'collecting')

    def test_unknown_or_missing_trial_status_fails_before_advancing(self):
        cases = {
            'unknown': {'candidate_id': 'c1', 'status': 'unexpected'},
            'missing': {'candidate_id': 'c1'},
            'null': {'candidate_id': 'c1', 'status': None},
        }
        for label, trial in cases.items():
            with self.subTest(label=label):
                for path in (self.root / 'trials').glob('*.json'):
                    path.unlink()
                path = self.root / 'trials' / 'c1.json'
                evolution.write_json(path, trial)

                with patch.object(evolution, 'write_json') as write, \
                     patch.object(evolution, 'run_trial') as run:
                    with self.assertRaisesRegex(ValueError, 'unknown or missing status'):
                        evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)],
                                                 25, 100, replay_executable=self.binary)

                write.assert_not_called()
                run.assert_not_called()
                self.assertEqual(evolution.json.loads(path.read_text(encoding='utf-8')), trial)

    def test_the_binary_defaults_to_the_command_when_not_given(self):
        import hashlib
        self.review('2026-11-19')
        self.archive('2026-11-19')
        self.archive('2026-11-20')
        with patch.object(evolution, 'run_trial',
                          return_value={'status': 'collecting',
                                        'reasons': ['insufficient_forward_days']}):
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100)
        trial = evolution.json.loads(
            (self.root / 'trials' / 'c1.json').read_text(encoding='utf-8'))
        self.assertEqual(trial['binary_sha256'],
                         hashlib.sha256(b'replay-binary-v1').hexdigest())

    def test_a_changed_binary_blocks_an_existing_collecting_trial(self):
        self.review('2026-11-19')
        self.archive('2026-11-19')
        self.archive('2026-11-20')
        evolution.write_json(self.root / 'trials' / 'c1.json', {
            'candidate_id': 'c1', 'status': 'collecting', 'evaluated_through': '2026-11-20',
            'binary_sha256': 'not-the-current-build', 'formed_on': '2026-11-19',
            'expected_bps': 25, 'pilot_stdev_bps': 100})
        with patch.object(evolution, 'run_trial') as run:
            evolution.advance_trials(self.root, '2026-11-21', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)
        run.assert_not_called()
        trial = evolution.json.loads(
            (self.root / 'trials' / 'c1.json').read_text(encoding='utf-8'))
        self.assertEqual(trial['status'], 'blocked')
        self.assertEqual(trial['reasons'], ['replay_binary_changed_requires_review'])

    def test_a_normal_trial_is_allowed_when_the_total_budget_is_sufficient(self):
        self.review('2026-11-19')
        self.archive('2026-11-19')
        self.archive('2026-11-20')
        with patch.object(evolution, 'monotonic', return_value=1000.0), \
             patch.object(evolution, 'run_trial',
                          return_value={'status': 'collecting',
                                        'reasons': ['insufficient_forward_days']}) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary,
                                     trial_timeout_secs=1800, trial_budget_secs=2700)
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs['timeout_secs'], 1800)

    def test_the_total_budget_caps_a_single_trial_timeout(self):
        self.review('2026-11-19')
        self.archive('2026-11-19')
        self.archive('2026-11-20')
        with patch.object(evolution, 'monotonic', return_value=0.0), \
             patch.object(evolution, 'run_trial',
                          return_value={'status': 'collecting',
                                        'reasons': ['insufficient_forward_days']}) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary,
                                     trial_timeout_secs=1800, trial_budget_secs=100)
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs['timeout_secs'], 100)

    def test_budget_exhaustion_stops_new_trials_and_preserves_collecting(self):
        import hashlib
        pause = {'kind': 'weak_entry_pause'}
        buffer = {'kind': 'weak_entry_buffer', 'points': 5}
        self.review('2026-11-18', candidate_id='buffer', policy=buffer)
        evolution.write_json(self.root / 'trials' / 'pause.json', {
            'candidate_id': 'pause', 'status': 'collecting',
            'policy': pause, 'formed_on': '2026-11-18',
            'evaluated_through': '2026-11-19',
            'binary_sha256': hashlib.sha256(self.binary.read_bytes()).hexdigest(),
            'expected_bps': 25, 'pilot_stdev_bps': 100,
        })
        for day in ('2026-11-18', '2026-11-19', '2026-11-20'):
            self.archive(day)
        clock = {'now': 0.0}

        def run_once(*args, **kwargs):
            clock['now'] = 90.0
            return {'status': 'collecting', 'reasons': ['insufficient_forward_days']}

        stderr = io.StringIO()
        with patch.object(evolution, 'monotonic', side_effect=lambda: clock['now']), \
             patch.object(evolution, 'run_trial', side_effect=run_once) as run, \
             redirect_stderr(stderr):
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary,
                                     trial_timeout_secs=1800, trial_budget_secs=100)

        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs['timeout_secs'], 100)
        trial = evolution.json.loads(
            (self.root / 'trials' / 'pause.json').read_text(encoding='utf-8'))
        self.assertEqual(trial['status'], 'collecting')
        self.assertEqual(trial['evaluated_through'], '2026-11-19')
        self.assertIn('trial_budget_exhausted', stderr.getvalue())

    def test_daily_passes_the_binary_through_to_the_trial_step(self):
        db = Mock()
        db.execute.return_value.fetchall.return_value = [(0,)]
        self.binary.write_bytes(b'replay-binary-v1')
        with patch.object(evolution, 'collect', return_value={'day': '2026-11-20'}), \
             patch.object(evolution, 'export'), \
             patch.object(evolution, 'review',
                          return_value={'model_review_status': 'complete'}), \
             patch.object(evolution, 'advance_trials') as advance:
            evolution.daily(db, self.root, '2026-11-20', self.root / 'unused.json',
                            model_on=False, replay_command=[str(self.binary), 'replay-intraday'],
                            replay_executable=self.binary, trial_budget_secs=900)
        self.assertEqual(advance.call_args.kwargs['replay_executable'], self.binary)
        self.assertEqual(advance.call_args.kwargs['trial_budget_secs'], 900)

    def test_a_failed_trial_is_recorded_and_does_not_block_another_policy(self):
        pause = {'kind': 'weak_entry_pause'}
        buffer = {'kind': 'weak_entry_buffer', 'points': 5}
        self.review('2026-11-18', candidate_id='pause', policy=pause)
        self.review('2026-11-19', candidate_id='buffer', policy=buffer)
        for day in ('2026-11-18', '2026-11-19', '2026-11-20'):
            self.archive(day)
        outcomes = [evolution.TrialFailed('replay exploded'),
                    {'status': 'collecting', 'reasons': ['insufficient_forward_days']}]
        with patch.object(evolution, 'run_trial', side_effect=outcomes) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)

        self.assertEqual(run.call_count, 2)
        self.assertFalse((self.root / 'trials' / 'pause.json').exists())
        self.assertTrue((self.root / 'trials' / 'buffer.json').exists())
        errors = evolution.json.loads(
            (self.root / 'errors' / '2026-11-20.json').read_text(encoding='utf-8'))
        self.assertEqual(errors['pause']['type'], 'TrialFailed')
        self.assertIn('replay exploded', errors['pause']['message'])

    def test_a_corrupt_trial_file_is_skipped_and_other_policies_continue(self):
        pause = {'kind': 'weak_entry_pause'}
        buffer = {'kind': 'weak_entry_buffer', 'points': 5}
        self.review('2026-11-18', candidate_id='pause', policy=pause)
        self.review('2026-11-19', candidate_id='buffer', policy=buffer)
        for day in ('2026-11-18', '2026-11-19', '2026-11-20'):
            self.archive(day)
        (self.root / 'trials' / 'junk.json').write_text('{not json', encoding='utf-8')
        (self.root / 'errors').mkdir()
        (self.root / 'errors' / '2026-11-20.json').write_text('{broken', encoding='utf-8')

        def fake_run(_root, _command, candidate, _archives, **kwargs):
            return {'status': 'collecting', 'reasons': ['insufficient_forward_days'],
                    'evaluated_through': '2026-11-20'}

        with patch.object(evolution, 'run_trial', side_effect=fake_run) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)

        self.assertEqual(run.call_count, 2)
        self.assertTrue((self.root / 'trials' / 'pause.json').exists())
        self.assertTrue((self.root / 'trials' / 'buffer.json').exists())
        errors = evolution.json.loads(
            (self.root / 'errors' / '2026-11-20.json').read_text(encoding='utf-8'))
        self.assertIn('trial:junk', errors)
        self.assertIn('JSONDecodeError', errors['trial:junk']['type'])

    def test_a_corrupt_review_file_is_skipped_and_other_policies_continue(self):
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        (self.root / 'reviews' / '2026-11-18.json').write_text('{not json', encoding='utf-8')
        self.review('2026-11-19', candidate_id='buffer', policy=policy)
        for day in ('2026-11-19', '2026-11-20'):
            self.archive(day)

        with patch.object(evolution, 'run_trial',
                          return_value={'status': 'collecting',
                                        'reasons': ['insufficient_forward_days'],
                                        'evaluated_through': '2026-11-20'}) as run:
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)

        run.assert_called_once()
        self.assertEqual(run.call_args.args[2]['candidate_id'], 'buffer')
        errors = evolution.json.loads(
            (self.root / 'errors' / '2026-11-20.json').read_text(encoding='utf-8'))
        self.assertIn('review:2026-11-18', errors)

    def test_a_failed_collecting_trial_keeps_collecting_and_records_the_error(self):
        import hashlib
        policy = {'kind': 'weak_entry_buffer', 'points': 5}
        for day in ('2026-11-18', '2026-11-19', '2026-11-20'):
            self.archive(day)
        evolution.write_json(self.root / 'trials' / 'c1.json', {
            'candidate_id': 'c1', 'status': 'collecting',
            'policy': policy, 'formed_on': '2026-11-18',
            'evaluated_through': '2026-11-19',
            'binary_sha256': hashlib.sha256(self.binary.read_bytes()).hexdigest(),
            'expected_bps': 25, 'pilot_stdev_bps': 100,
        })
        with patch.object(evolution, 'run_trial',
                          side_effect=evolution.TrialFailed('trial timed out')):
            evolution.advance_trials(self.root, '2026-11-20', [str(self.binary)], 25, 100,
                                     replay_executable=self.binary)

        trial = evolution.json.loads(
            (self.root / 'trials' / 'c1.json').read_text(encoding='utf-8'))
        self.assertEqual(trial['status'], 'collecting')
        self.assertEqual(trial['evaluated_through'], '2026-11-19')
        self.assertEqual(trial['last_error']['type'], 'TrialFailed')
        errors = evolution.json.loads(
            (self.root / 'errors' / '2026-11-20.json').read_text(encoding='utf-8'))
        self.assertIn('trial timed out', errors['c1']['message'])

    def test_daily_still_runs_the_review_when_advancing_trials_fails(self):
        db = Mock()
        db.execute.return_value.fetchall.return_value = [(0,)]
        (self.root / 'trials' / 'broken.json').write_text('{not json', encoding='utf-8')
        evolution.write_json(self.root / 'trials' / 'no-form.json', {
            'status': 'blocked', 'evaluated_through': '2026-11-20',
        })
        with patch.object(evolution, 'collect', return_value={'day': '2026-11-20'}), \
             patch.object(evolution, 'export'), \
             patch.object(evolution, 'advance_trials',
                          side_effect=RuntimeError('bad trial state')), \
             patch.object(evolution, 'review',
                          return_value={'model_review_status': 'complete'}) as review:
            result = evolution.daily(db, self.root, '2026-11-20',
                                     self.root / 'unused.json', model_on=True,
                                     replay_command=[str(self.binary)])

        review.assert_called_once_with({'day': '2026-11-20'}, [], model_on=True)
        self.assertEqual(result['model_review_status'], 'complete')
        errors = evolution.json.loads(
            (self.root / 'errors' / '2026-11-20.json').read_text(encoding='utf-8'))
        self.assertEqual(errors['advance_trials']['message'], 'bad trial state')


class RunLockTests(unittest.TestCase):
    @unittest.skipUnless(evolution._fcntl or evolution._msvcrt, 'no OS file lock available')
    def test_a_second_run_cannot_take_the_same_root(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            with evolution.run_lock(root):
                with self.assertRaises(evolution.EvolutionAlreadyRunning):
                    with evolution.run_lock(root):
                        pass
            with evolution.run_lock(root):
                self.assertTrue((root / 'evolution.lock').is_file())

    @unittest.skipUnless(evolution._fcntl or evolution._msvcrt, 'no OS file lock available')
    def test_the_lock_can_wait_for_a_running_job_to_finish(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            holder = evolution.run_lock(root)
            holder.__enter__()
            timer = threading.Timer(0.3, lambda: holder.__exit__(None, None, None))
            timer.start()
            started = time.monotonic()
            try:
                with evolution.run_lock(root, wait_secs=10):
                    waited = time.monotonic() - started
            finally:
                timer.join()
            self.assertGreaterEqual(waited, 0.25)
            self.assertLess(waited, 5)


class TrialExecutionTests(unittest.TestCase):
    @staticmethod
    def _payload(day, *symbols):
        return ''.join(json.dumps({
            'round_id': f'{day}-0930{second:02d}',
            'quote_time': f'{day}T09:30:{second:02d}+08:00',
            'quotes': [{'symbol': symbol, 'price_cents': 1000, 'prev_close_cents': 1000}],
        }) + '\n' for second, symbol in enumerate(symbols))

    @classmethod
    def _archive(cls, root, day, payload=None):
        if payload is None:
            payload = cls._payload(day, 'A')
        archive = root / f'{day}.jsonl.gz'
        with gzip.open(archive, 'wt', encoding='utf-8', newline='\n') as stream:
            stream.write(payload)
        return archive

    @staticmethod
    def _candidate(day='2026-11-19'):
        return {'candidate_id': 'c1', 'formed_on': day,
                'policy': {'kind': 'weak_entry_pause'}}

    @staticmethod
    def _replay_script():
        return (
            'import json, sys\n'
            'header = json.loads(sys.stdin.readline())\n'
            'json.loads(sys.stdin.readline())\n'
            'json.dump({"formed_on": header["formed_on"],'
            ' "policy": header["policy"],'
            ' "fill_timing": "next_executable_snapshot",'
            ' "days": [{"day": "2026-11-20", "return_bps": [0, 1],'
            ' "covered_buckets": 80}]}, sys.stdout)\n'
        )

    def test_a_successful_trial_streams_its_archive_and_parses_the_replay(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            candidate = {'candidate_id': 'c1', 'formed_on': '2026-11-19',
                         'policy': {'kind': 'weak_entry_pause'}}
            script = (
                'import json, sys\n'
                'header = json.loads(sys.stdin.readline())\n'
                'json.loads(sys.stdin.readline())\n'
                'json.dump({"formed_on": header["formed_on"],'
                ' "policy": header["policy"],'
                ' "fill_timing": "next_executable_snapshot",'
                ' "days": [{"day": "2026-11-20", "return_bps": [0, 1],'
                ' "covered_buckets": 80}]}, sys.stdout)\n'
            )
            result = evolution.run_trial(
                root, [sys.executable, '-c', script], candidate, [archive],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30)
            self.assertEqual(result['candidate_id'], 'c1')
            self.assertEqual(result['forward_days'], 1)
            self.assertEqual(result['days'], [{'day': '2026-11-20', 'return_bps': [0, 1],
                                               'covered_buckets': 80}])

    def test_replay_skips_restart_overlap_and_keeps_the_next_round(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            quotes = [{'symbol': '600000.SH', 'price_cents': 1000, 'prev_close_cents': 1000}]
            first = {'round_id': '2026-12-02-135402',
                     'quote_time': '2026-12-02T05:54:02.990125+00:00', 'quotes': quotes}
            overlap = {'round_id': '2026-12-02-135455',
                       'quote_time': '2026-12-02T13:53:48+08:00', 'quotes': quotes}
            following = {'quote_time': '2026-12-02T13:56:00+08:00',
                         'round_id': '2026-12-02-135600', 'quotes': quotes}
            archive = self._archive(root, '2026-12-02', ''.join(
                json.dumps(row) + '\n' for row in (first, overlap, following)))

            # A second archive can repeat either an ID or an instant. The
            # duplicate with a later time must not advance the replay clock.
            duplicate = {**first, 'quote_time': '2026-12-03T10:00:00+08:00'}
            equal_time = {**following, 'round_id': '2026-12-02-135601',
                          'quote_time': '2026-12-02T05:56:00+00:00'}
            next_day = {'round_id': '2026-12-03-093000',
                        'quote_time': '2026-12-03T09:30:00+08:00', 'quotes': quotes}
            second = self._archive(root, '2026-12-03', ''.join(
                json.dumps(row) + '\n' for row in (duplicate, equal_time, next_day)))

            for label, archives, kept, cache_limit in (
                ('gzip', [archive], [first, following], 0),
                ('cache-build', [archive, second], [first, following, next_day], 1 << 20),
                ('cache-hit', [archive, second], [first, following, next_day], 1 << 20),
            ):
                with self.subTest(label=label):
                    script = (
                        'import json, sys\n'
                        'header = json.loads(sys.stdin.readline())\n'
                        f'if list(map(json.loads, sys.stdin)) != {kept!r}:\n'
                        '    sys.exit("unexpected replay rounds")\n'
                        'json.dump({"formed_on": header["formed_on"],'
                        ' "policy": header["policy"],'
                        ' "fill_timing": "next_executable_snapshot",'
                        ' "days": [{"day": "2026-12-02", "return_bps": [0, 1],'
                        ' "covered_buckets": 80}]}, sys.stdout)\n'
                    )
                    with patch.object(evolution.gzip, 'open', wraps=evolution.gzip.open) as opener:
                        result = evolution.run_trial(
                            root, [sys.executable, '-c', script], self._candidate('2026-12-01'),
                            archives, expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                            cache_limit_bytes=cache_limit)
                    self.assertEqual(result['forward_days'], 1)
                    self.assertEqual(opener.call_count, 0 if label == 'cache-hit' else len(archives))

    def test_a_replay_that_exceeds_the_trial_timeout_is_killed(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = root / '2026-11-19.jsonl.gz'
            with gzip.open(archive, 'wt', encoding='utf-8') as stream:
                stream.write('')
            candidate = {'candidate_id': 'c1', 'formed_on': '2026-11-19',
                         'policy': {'kind': 'weak_entry_pause'}}
            command = [sys.executable, '-c', 'import time; time.sleep(30)']
            started = time.monotonic()
            with self.assertRaisesRegex(evolution.TrialFailed, 'exceeded'):
                evolution.run_trial(root, command, candidate, [archive],
                                    expected_bps=25, pilot_stdev_bps=100,
                                    timeout_secs=0.5)
            self.assertLess(time.monotonic() - started, 20)

    def test_two_trials_decompress_one_source_only_once(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19', self._payload('2026-11-19', 'A', 'B'))
            candidate = self._candidate()
            command = [sys.executable, '-c', self._replay_script()]
            source_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
            decompressed = gzip.decompress(archive.read_bytes())
            entry = root / evolution.REPLAY_INPUT_CACHE_DIR / f'src-{source_sha256}'
            real_open = evolution.gzip.open
            with patch.object(evolution.gzip, 'open', side_effect=real_open) as opener:
                result = evolution.run_trial(
                    root, command, candidate, [archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=1024 * 1024)
                self.assertEqual(result['forward_days'], 1)
                stale = entry / '.day-abandoned.tmp'
                notes = entry / 'notes.txt'
                stale.write_bytes(b'incomplete')
                notes.write_text('keep', encoding='utf-8')
                result = evolution.run_trial(
                    root, command, candidate, [archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=1024 * 1024)
                self.assertEqual(result['forward_days'], 1)

            self.assertEqual(opener.call_count, 1)
            self.assertFalse(stale.exists())
            self.assertEqual(notes.read_text(encoding='utf-8'), 'keep')
            ready = json.loads((entry / 'ready.json').read_text(encoding='utf-8'))
            self.assertEqual(ready, {
                'cache_version': evolution.REPLAY_INPUT_CACHE_VERSION,
                'source_sha256': source_sha256,
                'output_sha256': hashlib.sha256(decompressed).hexdigest(),
                'size': len(decompressed),
                'day_mtime_ns': (entry / 'day.ndjson').stat().st_mtime_ns,
            })
            self.assertEqual((entry / 'day.ndjson').read_bytes(), decompressed)

    def test_a_cache_hit_reuses_the_process_verification_without_rehashing(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            command = [sys.executable, '-c', self._replay_script()]
            candidate = self._candidate()
            evolution._VERIFIED_CACHE_ENTRIES.clear()
            evolution.run_trial(
                root, command, candidate, [archive],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                cache_limit_bytes=1024 * 1024)
            evolution._VERIFIED_CACHE_ENTRIES.clear()
            hashed = []
            real_hash = evolution._file_sha256

            def record(path, *args, **kwargs):
                hashed.append(Path(path).name)
                return real_hash(path, *args, **kwargs)

            with patch.object(evolution, '_file_sha256', side_effect=record):
                for _ in range(2):
                    evolution.run_trial(
                        root, command, candidate, [archive],
                        expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                        cache_limit_bytes=1024 * 1024)

            self.assertEqual(hashed.count('day.ndjson'), 1)

    def test_stdin_bytes_match_decompressed_input_with_and_without_cache(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            base = Path(directory)
            archive = self._archive(base, '2026-11-19', self._payload('2026-11-19', 'A', 'B'))
            second_archive = self._archive(base, '2026-11-20', self._payload('2026-11-20', 'C'))
            candidate = self._candidate()
            header = {'formed_on': candidate['formed_on'],
                      'policy': candidate['policy'],
                      'initial_cash_cents': 10_000_000}
            expected = ((json.dumps(header) + '\n').encode('utf-8')
                        + gzip.decompress(archive.read_bytes())
                        + gzip.decompress(second_archive.read_bytes()))
            script = (
                'import hashlib, json, sys\n'
                'data = sys.stdin.buffer.read()\n'
                'header = json.loads(data.splitlines()[0])\n'
                'json.dump({"formed_on": header["formed_on"],'
                ' "policy": header["policy"],'
                ' "fill_timing": "next_executable_snapshot",'
                ' "days": [{"day": "2026-11-20", "return_bps": [0, 1],'
                ' "covered_buckets": 80}],'
                ' "stdin_size": len(data),'
                ' "stdin_sha256": hashlib.sha256(data).hexdigest()}, sys.stdout)\n'
            )
            command = [sys.executable, '-c', script]
            captures = []
            second_cache_key = 'src-' + hashlib.sha256(second_archive.read_bytes()).hexdigest()
            copy_cached = evolution._copy_file_to_deadline

            def fail_second_day(source, target, *args):
                copied_time = copy_cached(source, target, *args)
                if source.parent.name == second_cache_key:
                    target.write(b'incomplete cached day\n')
                    raise OSError('cache read failed after a partial copy')
                return copied_time

            def capture(replay, **_kwargs):
                captures.append(replay)
                return {'status': 'blocked', 'reasons': ['insufficient_forward_days']}

            with patch.object(evolution, 'evaluate', side_effect=capture):
                evolution.run_trial(
                    base / 'uncached', command, candidate,
                    [archive, second_archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=0)
                evolution.run_trial(
                    base / 'cached', command, candidate,
                    [archive, second_archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=1024 * 1024)

                with patch.object(evolution, '_copy_file_to_deadline', side_effect=fail_second_day), \
                     patch.object(evolution.gzip, 'open', wraps=evolution.gzip.open) as opener:
                    evolution.run_trial(
                        base / 'cached', command, candidate,
                        [archive, second_archive],
                        expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                        cache_limit_bytes=1024 * 1024)
                opener.assert_called_once_with(second_archive, 'rb')

            self.assertEqual(len(captures), 3)
            self.assertEqual(captures[0], captures[1])
            self.assertEqual(captures[0], captures[2])
            self.assertEqual(captures[0]['stdin_size'], len(expected))
            self.assertEqual(captures[0]['stdin_sha256'],
                             hashlib.sha256(expected).hexdigest())
            self.assertFalse(
                (base / 'uncached' / evolution.REPLAY_INPUT_CACHE_DIR).exists())

    def test_a_corrupt_cached_day_is_rebuilt_from_the_source(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            candidate = self._candidate()
            command = [sys.executable, '-c', self._replay_script()]
            source_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
            decompressed = gzip.decompress(archive.read_bytes())
            entry = root / evolution.REPLAY_INPUT_CACHE_DIR / f'src-{source_sha256}'
            real_open = evolution.gzip.open
            with patch.object(evolution.gzip, 'open', side_effect=real_open) as opener:
                evolution.run_trial(
                    root, command, candidate, [archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=1024 * 1024)
                (entry / 'day.ndjson').write_bytes(b'X' * len(decompressed))
                result = evolution.run_trial(
                    root, command, candidate, [archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=1024 * 1024)

            self.assertEqual(result['forward_days'], 1)
            self.assertEqual(opener.call_count, 2)
            self.assertEqual((entry / 'day.ndjson').read_bytes(), decompressed)
            ready = json.loads((entry / 'ready.json').read_text(encoding='utf-8'))
            self.assertEqual(ready['size'], len(decompressed))
            self.assertEqual(ready['output_sha256'],
                             hashlib.sha256(decompressed).hexdigest())

    def test_a_failed_cache_rebuild_falls_back_to_gzip(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            candidate = self._candidate()
            command = [sys.executable, '-c', self._replay_script()]
            source_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
            entry = root / evolution.REPLAY_INPUT_CACHE_DIR / f'src-{source_sha256}'
            evolution.run_trial(
                root, command, candidate, [archive],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                cache_limit_bytes=1024 * 1024)
            (entry / 'day.ndjson').write_bytes(b'corrupt')

            real_open = evolution.gzip.open
            calls = 0

            def fail_first_rebuild(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError('cache rebuild failed')
                return real_open(*args, **kwargs)

            with patch.object(evolution.gzip, 'open',
                              side_effect=fail_first_rebuild):
                result = evolution.run_trial(
                    root, command, candidate, [archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=1024 * 1024)

            self.assertEqual(result['forward_days'], 1)
            self.assertEqual(calls, 2)
            self.assertFalse((entry / 'ready.json').exists())

    def test_a_day_larger_than_the_cache_budget_is_not_cached(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            decompressed = gzip.decompress(archive.read_bytes())
            source_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
            entry = root / evolution.REPLAY_INPUT_CACHE_DIR / f'src-{source_sha256}'
            evolution.run_trial(
                root, [sys.executable, '-c', self._replay_script()],
                self._candidate(), [archive],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                cache_limit_bytes=1024 * 1024)
            self.assertTrue((entry / 'day.ndjson').is_file())

            result = evolution.run_trial(
                root, [sys.executable, '-c', self._replay_script()],
                self._candidate(), [archive],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                cache_limit_bytes=len(decompressed) - 1)

            self.assertEqual(result['forward_days'], 1)
            self.assertEqual(
                list((root / evolution.REPLAY_INPUT_CACHE_DIR).glob('src-*/day.ndjson')),
                [])
            self.assertEqual(
                list((root / evolution.REPLAY_INPUT_CACHE_DIR).glob('src-*/.day-*.tmp')),
                [])

    def test_insufficient_cache_disk_headroom_falls_back_without_files(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            with patch.object(evolution, '_cache_has_headroom', return_value=False):
                result = evolution.run_trial(
                    root, [sys.executable, '-c', self._replay_script()],
                    self._candidate(), [archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30)

            self.assertEqual(result['forward_days'], 1)
            self.assertFalse((root / evolution.REPLAY_INPUT_CACHE_DIR).exists())

    def test_replay_disk_budget_disables_cache_before_opening_stdin(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            cache_limit = 1024 * 1024
            input_bytes = 4096
            free = (input_bytes + cache_limit + evolution.REPLAY_INPUT_CACHE_RESERVE_BYTES
                    - 1)
            events = []
            real_budget = evolution._cache_limit_for_trial
            real_temp = evolution.NamedTemporaryFile

            def budget(*args, **kwargs):
                self.assertEqual(events, [])
                events.append('budget')
                return real_budget(*args, **kwargs)

            def temporary_file(*args, **kwargs):
                events.append('stdin')
                return real_temp(*args, **kwargs)

            with patch.object(evolution, '_replay_input_bytes',
                              return_value=input_bytes), \
                 patch.object(evolution.shutil, 'disk_usage',
                              return_value=Mock(free=free)), \
                 patch.object(evolution, '_cache_limit_for_trial',
                              side_effect=budget), \
                 patch.object(evolution, 'NamedTemporaryFile',
                              side_effect=temporary_file), \
                 patch.object(evolution, '_cached_replay_input') as cached:
                result = evolution.run_trial(
                    root, [sys.executable, '-c', self._replay_script()],
                    self._candidate(), [archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=cache_limit)

            self.assertEqual(result['forward_days'], 1)
            cached.assert_not_called()
            self.assertEqual(events[:2], ['budget', 'stdin'])
            self.assertFalse((root / evolution.REPLAY_INPUT_CACHE_DIR).exists())

    def test_input_budget_counts_decompressed_gzip_bytes(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            payload = self._payload('2026-11-19', 'A', 'B')
            archive = self._archive(root, '2026-11-19', payload)

            self.assertEqual(
                evolution._gzip_uncompressed_size(archive), len(payload.encode('utf-8')))

    def test_prune_reclaims_incomplete_entries_and_temporary_files(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            cache_root = root / evolution.REPLAY_INPUT_CACHE_DIR
            cache_root.mkdir()
            only_day = cache_root / ('src-' + '0' * 64)
            temp_only = cache_root / ('src-' + '1' * 64)
            corrupt_ready = cache_root / ('src-' + '2' * 64)
            for entry in (only_day, temp_only, corrupt_ready):
                entry.mkdir()
            (only_day / 'day.ndjson').write_bytes(b'day without metadata')
            (temp_only / '.day-abandoned.tmp').write_bytes(b'abandoned')
            (corrupt_ready / 'day.ndjson').write_bytes(b'payload')
            (corrupt_ready / 'ready.json').write_text('{broken', encoding='utf-8')
            (corrupt_ready / 'notes.txt').write_text('keep me', encoding='utf-8')
            external = cache_root / 'operator-notes.txt'
            external.write_text('keep too', encoding='utf-8')

            evolution._prune_replay_input_cache(
                cache_root, 1024 * 1024, None, time.monotonic() + 30, 30)

            self.assertFalse(only_day.exists())
            self.assertFalse(temp_only.exists())
            self.assertFalse((corrupt_ready / 'day.ndjson').exists())
            self.assertFalse((corrupt_ready / 'ready.json').exists())
            self.assertEqual(
                (corrupt_ready / 'notes.txt').read_text(encoding='utf-8'), 'keep me')
            self.assertEqual(external.read_text(encoding='utf-8'), 'keep too')

    def test_cache_housekeeping_failure_does_not_fail_the_trial(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            with patch.object(evolution, '_prune_replay_input_cache',
                              side_effect=OSError('cache cleanup denied')):
                result = evolution.run_trial(
                    root, [sys.executable, '-c', self._replay_script()],
                    self._candidate(), [archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=1024 * 1024)

            self.assertEqual(result['forward_days'], 1)

    def test_stale_replay_temporaries_are_removed_without_touching_strangers(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            stale_stdin = root / f'{evolution._REPLAY_STDIN_PREFIX}dead.tmp'
            stale_output = root / f'{evolution._REPLAY_OUTPUT_PREFIX}dead.tmp'
            stranger = root / 'operator.tmp'
            for path in (stale_stdin, stale_output, stranger):
                path.write_bytes(b'left behind')

            result = evolution.run_trial(
                root, [sys.executable, '-c', self._replay_script()],
                self._candidate(), [archive],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30)

            self.assertEqual(result['forward_days'], 1)
            self.assertFalse(stale_stdin.exists())
            self.assertFalse(stale_output.exists())
            self.assertTrue(stranger.is_file())

    def test_lru_keeps_the_cache_bounded_and_preserves_unowned_files(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            first = self._archive(root, '2026-11-18')
            second = self._archive(root, '2026-11-19', self._payload('2026-11-19', 'B'))
            first_size = len(gzip.decompress(first.read_bytes()))
            self.assertEqual(first_size, len(gzip.decompress(second.read_bytes())))
            command = [sys.executable, '-c', self._replay_script()]
            cache_limit = first_size
            evolution.run_trial(
                root, command, self._candidate('2026-11-18'), [first],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                cache_limit_bytes=cache_limit)

            cache_root = root / evolution.REPLAY_INPUT_CACHE_DIR
            first_sha256 = hashlib.sha256(first.read_bytes()).hexdigest()
            first_entry = cache_root / f'src-{first_sha256}'
            external_at_root = cache_root / 'keep-me.txt'
            external_in_entry = first_entry / 'notes.txt'
            external_at_root.write_text('keep', encoding='utf-8')
            external_in_entry.write_text('keep too', encoding='utf-8')
            old = time.time() - 3600
            os.utime(first_entry / 'ready.json', (old, old))

            evolution.run_trial(
                root, command, self._candidate(), [second],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                cache_limit_bytes=cache_limit)

            second_sha256 = hashlib.sha256(second.read_bytes()).hexdigest()
            second_entry = cache_root / f'src-{second_sha256}'
            self.assertTrue(external_at_root.is_file())
            self.assertTrue(external_in_entry.is_file())
            self.assertTrue((second_entry / 'ready.json').is_file())
            self.assertFalse((first_entry / 'ready.json').exists())
            self.assertFalse((first_entry / 'day.ndjson').exists())
            cached_size = sum(
                path.stat().st_size for path in cache_root.glob('src-*/day.ndjson'))
            self.assertLessEqual(cached_size, cache_limit)

    def test_a_cache_hit_refreshes_lru_order(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            first = self._archive(root, '2026-11-17')
            second = self._archive(root, '2026-11-18', self._payload('2026-11-18', 'B'))
            third = self._archive(root, '2026-11-19', self._payload('2026-11-19', 'C'))
            entry_size = len(gzip.decompress(first.read_bytes()))
            cache_limit = entry_size * 2
            command = [sys.executable, '-c', self._replay_script()]
            for archive, formed_on in (
                    (first, '2026-11-17'), (second, '2026-11-18')):
                evolution.run_trial(
                    root, command, self._candidate(formed_on), [archive],
                    expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                    cache_limit_bytes=cache_limit)

            cache_root = root / evolution.REPLAY_INPUT_CACHE_DIR
            first_entry = cache_root / (
                'src-' + hashlib.sha256(first.read_bytes()).hexdigest())
            second_entry = cache_root / (
                'src-' + hashlib.sha256(second.read_bytes()).hexdigest())
            old = time.time() - 3600
            recent = time.time() - 1800
            os.utime(first_entry / 'ready.json', (old, old))
            os.utime(second_entry / 'ready.json', (recent, recent))

            evolution.run_trial(
                root, command, self._candidate('2026-11-17'), [first],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                cache_limit_bytes=cache_limit)
            evolution.run_trial(
                root, command, self._candidate(), [third],
                expected_bps=25, pilot_stdev_bps=100, timeout_secs=30,
                cache_limit_bytes=cache_limit)

            third_entry = cache_root / (
                'src-' + hashlib.sha256(third.read_bytes()).hexdigest())
            self.assertTrue((first_entry / 'day.ndjson').is_file())
            self.assertFalse((second_entry / 'day.ndjson').exists())
            self.assertTrue((third_entry / 'day.ndjson').is_file())

    def test_slow_preparation_honours_the_absolute_deadline(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            real_open = evolution.gzip.open

            class SlowStream:
                def __init__(self, inner):
                    self.inner = inner

                def __enter__(self):
                    self.inner.__enter__()
                    return self

                def __exit__(self, *args):
                    return self.inner.__exit__(*args)

                def readline(self):
                    time.sleep(0.3)
                    return self.inner.readline()

            started = time.monotonic()
            with patch.object(
                    evolution.gzip, 'open',
                    side_effect=lambda *args, **kwargs: SlowStream(
                        real_open(*args, **kwargs))):
                with self.assertRaisesRegex(evolution.TrialFailed, 'exceeded'):
                    evolution.run_trial(
                        root, [sys.executable, '-c', 'pass'],
                        self._candidate(), [archive],
                        expected_bps=25, pilot_stdev_bps=100,
                        timeout_secs=0.1, cache_limit_bytes=0)

            self.assertLess(time.monotonic() - started, 1.5)

    def test_a_late_evaluation_cannot_publish_a_research_result(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            archive = self._archive(root, '2026-11-19')
            replay_output = json.dumps({
                'formed_on': '2026-11-19',
                'policy': {'kind': 'weak_entry_pause'},
                'fill_timing': 'next_executable_snapshot',
                'days': [{'day': '2026-11-20', 'return_bps': [0, 1],
                          'covered_buckets': 80}],
            }).encode('utf-8')

            def fake_run(command, stdin, stdout, timeout):
                stdout.write(replay_output)
                stdout.flush()
                return evolution.subprocess.CompletedProcess(command, 0)

            def slow_evaluate(_replay, **_kwargs):
                time.sleep(0.6)
                return {'status': 'blocked', 'reasons': ['insufficient_forward_days']}

            with patch.object(evolution.subprocess, 'run', side_effect=fake_run), \
                 patch.object(evolution, 'evaluate', side_effect=slow_evaluate):
                with self.assertRaisesRegex(evolution.TrialFailed, 'exceeded'):
                    evolution.run_trial(
                        root, [sys.executable, '-c', 'pass'],
                        self._candidate(), [archive],
                        expected_bps=25, pilot_stdev_bps=100,
                        timeout_secs=0.4, cache_limit_bytes=0)


class ModuleContractTests(unittest.TestCase):
    def test_time_name_is_still_datetime_time(self):
        import datetime
        self.assertIs(evolution.time, datetime.time)
        self.assertEqual(evolution.time(15, 8), datetime.time(15, 8))


class MainEntryTests(unittest.TestCase):
    def test_close_review_logs_the_failure_even_when_the_next_run_succeeds(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            history = root / 'history.json'
            history.write_text('{}', encoding='utf-8')
            calendar = root / 'calendar.json'
            evolution.write_json(calendar, {'coverage_start': '2026-01-01',
                                            'coverage_end': '2026-12-31', 'holidays': []})
            report = root / 'reviews' / '2026-11-26.json'
            args = ['daily', '--db', str(root / 'ledger.sqlite3'), '--history', str(history),
                    '--calendar', str(calendar), '--root', str(root),
                    '--at', '2026-11-26T15:15:00+08:00', '--ai']
            evidence = {'day': '2026-11-26', 'pnl': {'positions': []}}
            failure = {'reason': 'HTTPError: 502', 'attempts': 1, 'elapsed_ms': 120}
            attempts = iter([None, {'model': 'fixture', 'raw_advice': {
                'summary': '已复核', 'counterevidence': '样本较少', 'candidates': [],
            }}])

            def request_review(*_args, log, **_kwargs):
                answer = next(attempts)
                if answer is None:
                    log.emit('ai_usage', attempt=1, status='request_error')
                    log.emit('ai_unavailable', **failure)
                return answer

            database = Mock()
            database.execute.return_value.fetchall.return_value = [(0,)]
            output = io.StringIO()
            with patch.object(evolution, 'read_ledger', return_value=database), \
                 patch.object(evolution, 'collect', return_value=evidence), \
                 patch.object(evolution, 'export'), \
                 patch.object(evolution.live_ai, 'raw_advice', side_effect=request_review), \
                 redirect_stdout(output):
                self.assertEqual(evolution.main(args), 2)
                unavailable = json.loads(report.read_text(encoding='utf-8'))
                self.assertEqual(unavailable['model_failure'], failure)
                self.assertEqual(unavailable['model_usage'][0]['status'], 'request_error')
                self.assertEqual(evolution.main(args), 0)
            summaries = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(summaries[0]['model_failure'], failure)
            self.assertEqual(summaries[1]['model_review_status'], 'complete')
            self.assertNotIn('model_failure', summaries[1])

    def test_the_daily_entry_point_still_calls_datetime_time(self):
        import datetime
        self.assertIs(evolution.time, datetime.time)
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            history = root / 'history.json'
            history.write_text('{}', encoding='utf-8')
            calendar = root / 'calendar.json'
            calendar.write_text(evolution.json.dumps({
                'coverage_start': '2026-01-01', 'coverage_end': '2026-12-31',
                'holidays': []}), encoding='utf-8')
            ledger = root / 'ledger.sqlite3'
            with patch.object(evolution, 'read_ledger') as read, \
                 patch.object(evolution, 'daily',
                              return_value={'model_review_status': 'complete'}) as daily:
                code = evolution.main([
                    'daily', '--db', str(ledger), '--history', str(history),
                    '--calendar', str(calendar), '--root', str(root),
                    '--at', '2026-11-26T15:15:00+08:00',
                    '--trial-budget', '1200'])
        self.assertEqual(code, 0)
        read.assert_called_once()
        daily.assert_called_once()
        self.assertEqual(daily.call_args.kwargs['trial_budget_secs'], 1200.0)

    def test_a_still_busy_lock_is_a_temporary_failure_not_a_silent_skip(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            history = root / 'history.json'
            history.write_text('{}', encoding='utf-8')
            calendar = root / 'calendar.json'
            calendar.write_text(evolution.json.dumps({
                'coverage_start': '2026-01-01', 'coverage_end': '2026-12-31',
                'holidays': []}), encoding='utf-8')
            output = io.StringIO()
            with patch.object(evolution, 'run_lock',
                              side_effect=evolution.EvolutionAlreadyRunning('busy')), \
                 patch.object(evolution, 'read_ledger') as read, \
                 redirect_stdout(output):
                code = evolution.main([
                    'daily', '--db', str(root / 'ledger.sqlite3'),
                    '--history', str(history), '--calendar', str(calendar),
                    '--root', str(root),
                    '--at', '2026-11-26T15:15:00+08:00'])
        self.assertEqual(code, 75)
        self.assertEqual(json.loads(output.getvalue())['status'], 'already_running')
        read.assert_not_called()


if __name__ == '__main__':
    unittest.main()
