# -*- coding: utf-8 -*-
"""Offline behavioural tests for the transport-only intraday scheduler.

Feed, HTTP, LLM, wall clock and sleep are injected. No network, real clock,
filesystem logging or real trading rule is exercised.
"""
from __future__ import annotations

from datetime import datetime, time as time_cls, timedelta, timezone
import io
import json
import os
import subprocess
from pathlib import Path
import sys
import unittest
from unittest import mock
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_paper_loop as loop  # noqa: E402

SHANGHAI = ZoneInfo("Asia/Shanghai")
QUOTE_TIME = "2026-11-13T10:03:00+08:00"  # Friday
FETCHED_AT = "2026-11-13T02:03:05+00:00"


def snapshot(*, quotes=None, quote_time=QUOTE_TIME, estimated=False):
    if quotes is None:
        quotes = [
            {"symbol": "600000.SH", "price_cents": 1010,
             "prev_close_cents": 1000, "high_cents": 1020, "low_cents": 990,
             "trailing_closes": [], "tradable": True},
            {"symbol": "000001.SZ", "price_cents": 990,
             "prev_close_cents": 1000, "high_cents": 1000, "low_cents": 980,
             "trailing_closes": [], "tradable": True},
        ]
    result = {"quotes": quotes, "quote_time": quote_time,
              "fetched_at": FETCHED_AT, "count": len(quotes),
              "source": "tencent_quote"}
    if estimated:
        result["quote_time_estimated"] = True
    return result


def round_response(*, equity=10_100_000):
    return {
        "round": {"round_id": "2026-11-13-100305", "equity_cents": equity},
        "decisions": [
            {"blocked_reason": "cash_budget"},
            {"blocked_reason": "cash_budget"},
            {"blocked_reason": "t_plus_one"},
        ],
        "trades": [{"symbol": "600000.SH", "side": "buy"}],
        "equity": {"equity_cents": equity, "account": {}},
        "ai": {"ok": False, "error": "no_advice", "application": {}},
    }


class AdviceAdapterTests(unittest.TestCase):
    def test_subprocess_returns_structured_neutral_advice_without_credentials(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("ASTOCK_LLM_")}
        script = Path(__file__).with_name("live_ai.py")
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(script)],
            input=json.dumps({"snapshot": snapshot(), "account": None, "trades": None,
                              "round_id": "fixture"}),
            encoding="utf-8", capture_output=True, env=env, check=True, timeout=10,
        )
        reply = json.loads(result.stdout)
        self.assertIsNone(reply["advice"])
        self.assertEqual(reply["events"], [{"event": "ai_unavailable", "round_id": "fixture",
                                            "reason": "missing_llm_credentials", "attempts": 0}])


def posts_round(url: str) -> bool:
    """Whether a request targets the live round endpoint.

    Matched on the path rather than the whole URL: the loop started sending
    `?summary=true` so a round returns counts instead of ~10 000 decision rows,
    and an `endswith` on the bare path quietly turned "one round was posted" into
    "zero" in every test that used it.
    """
    return url.split("?", 1)[0].endswith("/v2/live/round")


class FakeOpener:
    """Mock urlopen; records JSON requests and returns scripted responses."""

    def __init__(self, *, get=None, post=None, llm=None, fail_get=()):
        self.get = get or {}
        self.post = post or {}
        self.llm = llm
        self.fail_get = set(fail_get)
        self.calls = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        payload = (json.loads(request.data.decode("utf-8"))
                   if request.data else None)
        self.calls.append((request.get_method(), url, payload))
        if "/chat/completions" in url:
            if isinstance(self.llm, Exception):
                raise self.llm
            content = self.llm if isinstance(self.llm, str) else json.dumps(
                self.llm if self.llm is not None else {"confidence": 95,
                                                       "bias": 9999})
            body = {"choices": [{"message": {"content": content}}]}
            return io.BytesIO(json.dumps(body).encode("utf-8"))
        # Keys are written relative to the API root ("/account"), so strip
        # whichever /v2 prefix the route carries instead of only /v2/live.
        path = url.split("kernel.invalid", 1)[-1] or "/"
        if path.startswith("/v2/live"):
            path = path[len("/v2/live"):]
        elif path.startswith("/v2"):
            path = path[len("/v2"):]
        if request.get_method() == "GET":
            if path in self.fail_get or "/v2" + path in self.fail_get:
                raise OSError(f"kernel unavailable: {path}")
            default = [] if path == "/rounds?limit=1" else {}
            return io.BytesIO(json.dumps(self.get.get(path, default)).encode("utf-8"))
        return io.BytesIO(json.dumps(self.post.get(path, round_response())).encode("utf-8"))


class Clock:
    """Scripted system clock; each reading advances to the next instant."""

    def __init__(self, moments):
        self.moments = list(moments)
        self.index = 0

    def __call__(self):
        value = self.moments[min(self.index, len(self.moments) - 1)]
        self.index += 1
        return value


class SimulationOver(Exception):
    """Raised by AdvancingClock when the scripted window is exhausted."""


class AdvancingClock:
    """A clock whose virtual time actually moves when the loop sleeps.

    A static scripted clock cannot express "slept across the close and woke the
    next morning", so a sleep-to-open loop would look like an infinite spin.
    Here `sleep` advances the same instant the loop will read next.
    """

    def __init__(self, start, *, stop_at=None, max_reads=5000):
        self.now = start
        self.stop_at = stop_at
        self.reads = 0
        self.max_reads = max_reads

    def __call__(self):
        if self.stop_at is not None and self.now >= self.stop_at:
            raise SimulationOver(self.now)
        self.reads += 1
        if self.reads > self.max_reads:
            raise AssertionError("loop never terminated under the virtual clock")
        return self.now

    def sleep(self, seconds):
        self.now = self.now + timedelta(seconds=seconds)


def beijing(day: str, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:{second:02d}"
                                  ).replace(tzinfo=SHANGHAI)


def make_config(opener, *, feed_result=None, clock=None, ai_on=False,
                once=False, max_rounds=None, interval=180,
                close=time_cls(15, 0), sleep=None, llm_key="test-key", **config_options):
    outputs = (feed_result if isinstance(feed_result, list)
               else [feed_result or snapshot()])
    # A resident loop keeps asking for snapshots after the last scripted one;
    # pad generously so a test measures the loop, not an exhausted mock.
    if len(outputs) < 3000:
        outputs = outputs + [outputs[-1]] * (3000 - len(outputs))
    return loop.Config(
        api="http://kernel.invalid", universe="unused.txt", history_db=None,
        interval=interval, close=close, ai_on=ai_on, max_rounds=max_rounds,
        once=once, zone=SHANGHAI,
        llm_base="http://llm.invalid/v1", llm_key=llm_key,
        llm_model="deepseek-v4.1-flash", log_path=None, opener=opener,
        clock=clock or Clock([beijing("2026-11-13", 10, 3, 5)]),
        sleep=sleep or (lambda seconds: None),
        feed_builder=mock.Mock(side_effect=outputs),
        **config_options,
    )


class PulseVolumeTests(unittest.TestCase):
    def test_positive_deltas_use_the_previous_five_intervals_and_reset_daily(self):
        state = loop.RoundState()
        state.start_day("2026-11-13")
        samples = [
            (0, None), (100, None), (300, None), (600, 20_000), (600, None),
            (1_000, 20_000), (1_500, 20_000), (2_100, 20_000), (2_800, 17_500),
            (100_002_800, 1_000_000),
        ]
        for index, (volume, expected) in enumerate(samples):
            with self.subTest(volume=volume):
                raw = [{"symbol": "600000.SH", "volume": volume},
                       {"symbol": "000001.SZ", "volume": 1_000 + index * 50}]
                old_deltas = {symbol: list(values) for symbol, values in state.pulse_deltas.items()}
                quotes, volumes, deltas = loop.compute_pulse_volume_ratios(raw, state)
                self.assertEqual(quotes[0].get("pulse_volume_ratio_bps"), expected)
                self.assertEqual(quotes[1].get("pulse_volume_ratio_bps"),
                                 10_000 if index >= 3 else None)
                self.assertNotIn("pulse_volume_ratio_bps", raw[0])
                self.assertEqual({symbol: list(values) for symbol, values in state.pulse_deltas.items()},
                                 old_deltas)
                state.previous_volumes, state.pulse_deltas = volumes, deltas
        self.assertEqual(list(state.pulse_deltas["600000.SH"]),
                         [400, 500, 600, 700, 100_000_000])
        state.start_day("2026-11-13")
        self.assertEqual(state.previous_volumes["600000.SH"], 100_002_800)
        state.start_day("2026-11-16")
        self.assertEqual(state.previous_volumes, {})
        self.assertEqual(state.pulse_deltas, {})
        quotes, _, _ = loop.compute_pulse_volume_ratios(
            [{"symbol": "600000.SH", "volume": 30, "pulse_volume_ratio_bps": 10_000}], state)
        self.assertNotIn("pulse_volume_ratio_bps", quotes[0])

    def test_live_round_sends_the_same_pulse_to_kernel_and_digest(self):
        symbol = "600000.SH"
        opener = FakeOpener(
            get={"/account": {"positions": [{"symbol": symbol, "avg_cost_cents": 1_000}]}},
            post={"/settings/ai-advice": {"ok": True, "advice": {"confidence": 90}}},
        )
        config = make_config(opener, ai_on=True)
        state = loop.RoundState()
        kernel = loop.Kernel(config.api, opener=opener)
        blocks = {"news": None, "heat": None, "northbound": None}
        with mock.patch.object(loop, "fetch_optional_blocks", return_value=blocks), \
                loop.Log(None, stdout=io.StringIO()) as log:
            for minute, volume in [(3, 10_000), (6, 10_100), (9, 10_300), (12, 10_420), (18, 11_000)]:
                stamp = beijing("2026-11-13", 10, minute).isoformat()
                q = {"symbol": symbol, "price_cents": 1_000, "prev_close_cents": 1_000,
                     "open_cents": 1_000, "high_cents": 1_001, "low_cents": 999,
                     "volume": volume, "amount_cents": 1_001 * volume}
                raw = {**snapshot(quotes=[q], quote_time=stamp), "fetched_at": stamp}
                self.assertTrue(loop.run_round(config=config, kernel=kernel, log=log,
                                               state=state, snapshot=raw))
        rounds = [body for _, url, body in opener.calls if posts_round(url)]
        digests = [body for _, url, body in opener.calls if url.endswith("/settings/ai-advice")]
        self.assertEqual(len(rounds), len(digests))
        self.assertEqual([body["quotes"][0].get("pulse_volume_ratio_bps") for body in rounds],
                         [None, None, None, 8_000, None])
        for index, digest in enumerate(digests):
            for key in ("held_positions", "ranked_candidates"):
                row = digest[key][0]
                self.assertEqual(row["vwap_bps"], -10)
                self.assertEqual(row["main_force"], "washout" if index == 3 else "neutral")
                self.assertEqual(row.get("pulse_vol_x"), 0.8 if index == 3 else None)


class LivePaperLoopTests(unittest.TestCase):
    def test_memory_is_re_measured_at_each_session_boundary_not_per_round(self):
        """A frozen card describes the days it was built on, not today."""
        opener = FakeOpener(post={"/round": round_response()})
        config = make_config(opener)
        refresh = mock.Mock()
        config.refresh_memory = refresh
        state = loop.RoundState()
        kernel = loop.Kernel(config.api, opener=opener)
        with loop.Log(None, stdout=io.StringIO()) as log:
            for quote_time in (QUOTE_TIME,                     # Fri 10:03
                               "2026-11-13T10:06:00+08:00",    # same session
                               "2026-11-16T09:33:00+08:00"):   # next session
                fresh = snapshot(quote_time=quote_time)
                fresh["fetched_at"] = quote_time
                loop.run_round(config=config, kernel=kernel, log=log,
                               state=state, snapshot=fresh)
        self.assertEqual(refresh.call_count, 2,
                         "re-measure on the first round of each day, not every round")

    def test_round_id_uses_source_day_and_capture_time_and_retry_is_idempotent(self):
        day, stamp = loop.round_identity(snapshot())
        self.assertEqual(day, "2026-11-13-100305")
        self.assertEqual(stamp, "2026-11-13")
        self.assertEqual(loop.round_identity(snapshot())[0], day)

    def test_older_observation_stays_distinct_from_its_scheduled_round(self):
        raw = {"quote_time": "2026-12-02T09:29:57+08:00",
               "fetched_at": "2026-12-02T01:30:03+00:00"}
        self.assertEqual(loop.round_identity(raw), ("2026-12-02-093003", "2026-12-02"))
        self.assertEqual(loop.require_fresh_quote(raw).isoformat(), raw["quote_time"])

    def test_round_identity_converts_offset_to_shanghai_including_midnight(self):
        for value in ("2026-11-19T17:15:02Z", "2026-11-19T17:15:02.123+00:00",
                      "2026-11-20T01:15:02+08:00", "2026-11-20 01:15:02"):
            with self.subTest(value=value):
                self.assertEqual(loop.round_identity({"quote_time": value}),
                                 ("2026-11-20-011502", "2026-11-20"))

    def test_empty_snapshot_skips_kernel_without_posting(self):
        opener = FakeOpener()
        config = make_config(opener, feed_result=snapshot(quotes=[]))
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            loop.run_round(config=config, kernel=loop.Kernel(config.api, opener=opener),
                           log=log, state=loop.RoundState(),
                           snapshot=config.feed_builder())
        self.assertEqual([call for call in opener.calls if posts_round(call[1])], [])
        self.assertIn("empty_quote_snapshot", output.getvalue())

    def test_round_posts_snapshot_and_logs_kernel_outcome(self):
        opener = FakeOpener(post={"/round": round_response()})
        config = make_config(opener)
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            posted = loop.run_round(
                config=config, kernel=loop.Kernel(config.api, opener=opener),
                log=log, state=loop.RoundState(),
                snapshot=config.feed_builder())
        self.assertTrue(posted)
        methods = [(call[0], call[1], call[2]) for call in opener.calls]
        self.assertEqual(len(methods), 1)
        self.assertTrue(posts_round(methods[0][1]), methods[0][1])
        self.assertEqual(methods[0][2]["round_id"], "2026-11-13-100305")
        self.assertEqual(methods[0][2]["quote_time"], QUOTE_TIME)
        self.assertEqual(methods[0][2]["fetched_at"], FETCHED_AT)
        self.assertEqual(methods[0][2]["quotes"], snapshot()["quotes"])
        self.assertIsNone(methods[0][2]["advice"])
        record = json.loads(output.getvalue().strip().splitlines()[-1])
        self.assertEqual(record["decisions"], 3)
        self.assertEqual(record["trades"], 1)
        self.assertEqual(record["equity"], 10_100_000)
        self.assertEqual(record["ai"], {"ok": False, "error": "no_advice"})
        self.assertEqual(record["blocked_top3"],
                         [["cash_budget", 2], ["t_plus_one", 1]])

    def test_a_422_without_advice_is_not_retried(self):
        config = make_config(FakeOpener())
        kernel = mock.Mock(spec=loop.Kernel)
        output = io.StringIO()
        with (HTTPError(loop.ROUND_SUMMARY_PATH, 422, "invalid quotes", None, io.BytesIO()) as error,
              loop.Log(None, stdout=output) as log):
            kernel.post.side_effect = error
            posted = loop.run_round(config=config, kernel=kernel, log=log,
                                    state=loop.RoundState(), snapshot=snapshot())

        self.assertFalse(posted)
        self.assertEqual(kernel.post.call_count, 1)
        event = json.loads(output.getvalue())
        self.assertEqual((event["event"], event["http_status"]), ("round_post_failed", 422))

    def test_a_stale_quote_is_not_posted(self):
        # The Rust live-loop already refuses a snapshot it cannot place in the
        # session; the Python scheduler accepted one whose source time was
        # missing. A price that is an hour old is not the current market.
        opener = FakeOpener(post={"/round": round_response()})
        config = make_config(opener)
        stale = {**snapshot(), "quote_time": "2026-11-13T09:03:00+08:00",
                 "fetched_at": "2026-11-13T02:03:05+00:00"}  # 1h old at fetch
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            posted = loop.run_round(
                config=config, kernel=loop.Kernel(config.api, opener=opener),
                log=log, state=loop.RoundState(), snapshot=stale)
        self.assertFalse(posted)
        self.assertEqual(opener.calls, [], "no round may be submitted")
        self.assertIn("quote_stale", output.getvalue())

    def test_an_undated_quote_is_tradeable_only_inside_the_session(self):
        # `tencent_quote` returns prices with no timestamp at all, so every
        # round from it is flagged `quote_time_estimated`. Refusing all of them
        # stalled the scheduler for a whole session. The rule is narrower:
        # unverified provenance is acceptable only while we fetched it inside
        # the session ourselves, and unusable outside one.
        opener = FakeOpener(post={"/round": round_response()})
        config = make_config(opener)
        estimated = {**snapshot(), "quote_time_estimated": True}
        with loop.Log(None, stdout=io.StringIO()) as log:
            posted = loop.run_round(
                config=config, kernel=loop.Kernel(config.api, opener=opener),
                log=log, state=loop.RoundState(), snapshot=estimated)
        self.assertTrue(posted, "a 10:03 fetch is a live quote even without a source stamp")

        opener2 = FakeOpener(post={"/round": round_response()})
        config2 = make_config(opener2)
        outside = {**snapshot(), "quote_time_estimated": True,
                   "quote_time": "2026-11-13T20:03:00+08:00",   # after the close
                   "fetched_at": "2026-11-13T12:03:05+00:00"}
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            refused = loop.run_round(
                config=config2, kernel=loop.Kernel(config2.api, opener=opener2),
                log=log, state=loop.RoundState(), snapshot=outside)
        self.assertFalse(refused)
        self.assertEqual(opener2.calls, [])
        self.assertIn("quote_not_self_dated", output.getvalue())

    def test_a_quote_that_ages_out_during_the_ai_call_is_not_posted(self):
        # The AI call is the long pole. Freshness has to be re-checked at the
        # moment of posting, not only when the snapshot was ingested.
        opener = FakeOpener(get={"/account": {}, "/trades": []},
                            post={"/round": round_response()},
                            llm=json.dumps({"bias": 0, "blocked_symbols": []}))
        config = make_config(opener, ai_on=True)
        fresh = config.feed_builder()
        # The AI call took far longer than MAX_QUOTE_AGE. The round reads the
        # clock an implementation-defined number of times and `held_since` is
        # whichever read precedes the AI call, so pinning the sequence by index
        # measures nothing. Every read instead advances a full interval, which
        # makes any pair of reads more than MAX_QUOTE_AGE apart -- the condition
        # this test exists to check.
        ticks = [0.0]

        def clock():
            ticks[0] += 1_000.0
            return ticks[0]

        with loop.Log(None, stdout=io.StringIO()) as log,              mock.patch.object(loop.time, "monotonic", side_effect=clock):
            posted = loop.run_round(
                config=config, kernel=loop.Kernel(config.api, opener=opener),
                log=log, state=loop.RoundState(), snapshot=fresh)
        self.assertFalse(posted, "a quote that aged 15 minutes must not trade")
        self.assertFalse(any(posts_round(call[1]) for call in opener.calls))

    def test_initial_quote_age_and_ai_wait_count_toward_the_same_limit(self):
        captured = beijing("2026-11-13", 10, 12)
        clock = AdvancingClock(captured)
        raw = {**snapshot(quote_time=(captured - timedelta(minutes=9)).isoformat()),
               "fetched_at": captured.isoformat()}
        opener = FakeOpener(post={"/settings/ai-advice": {"ok": True, "advice": {"confidence": 80}}})
        config = make_config(opener, ai_on=True, clock=clock)
        kernel = loop.Kernel(config.api, opener=opener)
        real_post = kernel.post

        def post(path, payload, **kwargs):
            if path == "/v2/settings/ai-advice":
                clock.sleep(120)
            return real_post(path, payload, **kwargs)

        output = io.StringIO()
        with (loop.Log(None, stdout=output) as log,
              mock.patch.object(kernel, "post", side_effect=post),
              mock.patch.object(loop.time, "monotonic",
                                side_effect=lambda: (clock.now - captured).total_seconds()),
              mock.patch.object(loop, "fetch_optional_blocks",
                                return_value=dict.fromkeys(("news", "heat", "northbound")))):
            posted = loop.run_round(config=config, kernel=kernel, log=log,
                                    state=loop.RoundState(), snapshot=raw)

        self.assertFalse(posted)
        self.assertTrue(any(url.endswith("/settings/ai-advice") for _, url, _ in opener.calls))
        self.assertFalse(any(posts_round(url) for _, url, _ in opener.calls))
        event = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(event["event"], "round_skipped")
        self.assertIn("quote_stale", event["reason"])
        self.assertIn("660s", event["reason"])

    def test_a_hung_advice_call_cannot_stall_the_round(self):
        # The 2026-11-24 pattern: connect() to a dead provider stays in
        # SYN-SENT, urllib's per-operation timeout never fires, and rounds
        # spaced 18 minutes apart. The round must survive on the deadline.
        import time as clock_module
        opener = FakeOpener(post={"/round": round_response()})
        config = make_config(opener)

        real_post = loop.Kernel.post

        def hang_on_advice(self, path, payload):
            if path == "/v2/settings/ai-advice":
                clock_module.sleep(30)
            return real_post(self, path, payload)

        started = clock_module.monotonic()
        with mock.patch.object(loop, "AI_DEADLINE_SECS", 0.5):
            with mock.patch.object(loop.Kernel, "post", hang_on_advice):
                with loop.Log(None, stdout=io.StringIO()) as log:
                    posted = loop.run_round(
                        config=config, kernel=loop.Kernel(config.api, opener=opener),
                        log=log, state=loop.RoundState())
        elapsed = clock_module.monotonic() - started
        # The advice call is cut off, yet the round still posts on the
        # deterministic strategy rather than being lost.
        self.assertTrue(posted, "the round survives a dead provider")
        self.assertLess(elapsed, 10.0, f"the deadline must cut the call, took {elapsed:.1f}s")

    def test_an_unreachable_enrichment_does_not_hold_the_round(self):
        # 2026-11-24: an unreachable host left the socket in SYN-SENT and a
        # serial lookup stacked past the transport timeout, so five rounds were
        # lost while one enrichment call hung. A deadline must cut it off.
        import time as clock_module
        started = clock_module.monotonic()

        def hang():
            clock_module.sleep(30)
            return {"items": []}

        result = loop._with_deadline(hang, seconds=0.5, label="test")
        elapsed = clock_module.monotonic() - started
        self.assertIsNone(result, "an overdue enrichment yields nothing")
        self.assertLess(elapsed, 5.0, f"the deadline must cut it short, took {elapsed:.1f}s")

    def test_a_failing_enrichment_yields_nothing_and_never_raises(self):
        def boom():
            raise RuntimeError("provider down")
        self.assertIsNone(loop._with_deadline(boom, seconds=5, label="test"))

    def test_the_real_tencent_shape_keeps_rounds_running_all_session(self):
        # Reproduces the production 2026-11-24 stall: the source hands back no
        # timestamp, so `quote_time` is our fetch clock and the flag is true.
        # Every round was skipped and the session produced nothing. Inside a
        # session this must trade; outside one it must not.
        inside = [beijing("2026-11-24", 9, 33), beijing("2026-11-24", 11, 27),
                  beijing("2026-11-24", 13, 9), beijing("2026-11-24", 14, 57)]
        for moment in inside:
            stamp = moment.isoformat()
            ok = loop.require_fresh_quote(
                {"quote_time": stamp, "fetched_at": stamp, "quote_time_estimated": True})
            self.assertEqual(ok.hour, moment.hour, f"{stamp} must trade")
        for moment in (beijing("2026-11-24", 8, 55), beijing("2026-11-24", 12, 10),
                       beijing("2026-11-24", 15, 20), beijing("2026-11-22", 10, 30)):
            stamp = moment.isoformat()
            with self.assertRaises(loop.StaleQuote):
                loop.require_fresh_quote(
                    {"quote_time": stamp, "fetched_at": stamp, "quote_time_estimated": True})

    def test_raw_llm_json_is_transported_verbatim_without_python_policy(self):
        model_json = {"confidence": 7, "bias": 999999,
                      "blocked_symbols": ["600000.SH"],
                      "reason": "raw answer"}
        opener = FakeOpener(
            get={"/account": {"slots": [
                {"slot": "steady", "cash_cents": 100, "equity_cents": 200,
                 "positions": 1}]},
                 "/trades": [{"round_id": "r", "symbol": "600000.SH"}]},
            # A content failure is the case the direct path exists for: the
            # kernel answered, so repeating it elsewhere is not a double bill.
            # A timeout is deliberately *not* retried that way.
            post={"/round": round_response(),
                  "/settings/ai-advice": {"ok": False, "error": "empty_content"}},
            llm=json.dumps(model_json))
        config = make_config(opener, ai_on=True)
        with loop.Log(None, stdout=io.StringIO()) as log:
            loop.run_round(config=config,
                           kernel=loop.Kernel(config.api, opener=opener),
                           log=log, state=loop.RoundState(),
                           snapshot=config.feed_builder())
        llm_call = next(call for call in opener.calls
                        if "/chat/completions" in call[1])
        payload = json.loads(llm_call[2]["messages"][1]["content"])
        self.assertEqual(list(payload)[0], "stable", "cached prefix must lead")
        digest = {**payload["stable"], **payload["round"]}
        self.assertEqual(digest["quote_time"], QUOTE_TIME)
        self.assertEqual(digest["sample_count"], 2)
        self.assertEqual(digest["change_distribution"],
                         {"up": 1, "down": 1, "flat": 0})
        self.assertEqual(digest["slots"][0]["slot"], "steady")
        self.assertEqual(len(digest["recent_trades"]), 1)
        round_call = next(call for call in opener.calls
                          if posts_round(call[1]))
        self.assertEqual(round_call[2]["advice"], {
            "model": "deepseek-v4.1-flash", "raw_advice": model_json})

    def test_a_provider_timeout_still_posts_the_round_with_no_advice(self):
        """A dead provider must cost the round its advice, not the round.

        The kernel reports the provider failure itself now, and a timeout is
        classed as not worth repeating through the direct path -- so the round
        logs `ai_settings_failed` rather than the adapter's `ai_unavailable`.
        What matters is unchanged: the round is posted and carries no advice.
        """
        opener = FakeOpener(get={"/account": {}, "/trades": []},
                            post={"/round": round_response()})
        config = make_config(opener, ai_on=True)
        output = io.StringIO()
        real_post = loop.Kernel.post

        def timeout_on_advice(self, path, payload, **kwargs):
            if path == "/v2/settings/ai-advice":
                raise TimeoutError("model timeout")
            return real_post(self, path, payload, **kwargs)

        with mock.patch.object(loop.Kernel, "post", timeout_on_advice):
            with loop.Log(None, stdout=output) as log:
                posted = loop.run_round(
                    config=config, kernel=loop.Kernel(config.api, opener=opener),
                    log=log, state=loop.RoundState(),
                    snapshot=config.feed_builder())
        self.assertTrue(posted, "the round is still posted")
        self.assertIn("ai_settings_failed", output.getvalue())
        round_call = next(call for call in opener.calls if posts_round(call[1]))
        self.assertIsNone(round_call[2]["advice"], "no advice was bought")

    def test_close_posts_evolve_once_with_inert_accept_false(self):
        # Exercise the close path directly: one round recorded, then the close
        # handler. Running the whole loop here would depend on how many times
        # the virtual clock advances, which is not what this test is about.
        opener = FakeOpener(post={
            "/round": round_response(),
            "/evolve": {"preview": {"reason": "proposal_not_validated",
                                    "proposal": {"change": 1}}},
        })
        config = make_config(opener, feed_result=[snapshot()] * 4,
                             clock=AdvancingClock(beijing("2026-11-13", 14, 57)))
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            kernel = loop.Kernel(config.api, opener=opener)
            state = loop.RoundState()
            self.assertTrue(loop.run_round(config=config, kernel=kernel, log=log,
                                           state=state,
                                           snapshot=config.feed_builder()))
            loop.close_evolve(config=config, kernel=kernel, log=log,
                              state=state, now=beijing("2026-11-13", 15, 0, 1))
            # A second call for the same day must not post again.
            loop.close_evolve(config=config, kernel=kernel, log=log,
                              state=state, now=beijing("2026-11-13", 15, 3))

        evolve_calls = [call for call in opener.calls
                        if call[1].endswith("/v2/live/evolve")]
        self.assertEqual(len(evolve_calls), 1,
                         "one close, one proposal -- never one per poll")
        payload = evolve_calls[0][2]
        self.assertEqual(payload["day"], "2026-11-13")
        self.assertFalse(payload["accept"])
        self.assertEqual(payload["summary"]["round_count"], 1)
        self.assertEqual(payload["summary"]["round_ids"], ["2026-11-13-100305"])
        self.assertEqual(payload["summary"]["source"], "posted_round_responses")
        self.assertIn("evolve", output.getvalue())

    def test_close_waits_for_next_open_instead_of_exiting(self):
        """After the close the process must sleep to the next open, not exit.

        Exiting would hand the job to systemd's Restart=always, turning every
        closed-market minute into a start-exit cycle.
        """
        after_close = beijing("2026-11-13", 15, 30)   # Friday afternoon
        nxt = loop.next_session_open(after_close, SHANGHAI)
        self.assertEqual(nxt, beijing("2026-11-16", 9, 30),
                         "Friday close waits for Monday 09:30")

        weekend = loop.next_session_open(beijing("2026-11-14", 10, 0), SHANGHAI)
        self.assertEqual(weekend, beijing("2026-11-16", 9, 30),
                         "a Saturday waits for Monday, not another Saturday")

        morning = loop.next_session_open(beijing("2026-11-13", 8, 0), SHANGHAI)
        self.assertEqual(morning, beijing("2026-11-13", 9, 30),
                         "before the open waits for today")

    def test_once_runs_one_round_and_never_calls_evolve(self):
        opener = FakeOpener()
        clock = Clock([beijing("2026-11-13", 10, 3),
                       beijing("2026-11-13", 15, 1)])
        config = make_config(opener, clock=clock, once=True)
        with loop.Log(None, stdout=io.StringIO()) as log:
            loop.run_loop(config, log=log)
        self.assertEqual(len([call for call in opener.calls
                              if posts_round(call[1])]), 1)
        self.assertEqual([call for call in opener.calls
                          if call[1].endswith("/v2/live/evolve")], [])

    def test_resident_loop_recovers_from_feed_failure_at_next_boundary(self):
        opener = FakeOpener()
        clock = AdvancingClock(beijing("2026-11-13", 10, 3, 5))
        config = make_config(opener, clock=clock, sleep=clock.sleep, max_rounds=1,
                             feed_result=[loop.feed.FeedError("batch unavailable"), snapshot()])
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            self.assertEqual(loop.run_loop(config, log=log), 0)
        self.assertEqual(config.feed_builder.call_count, 2)
        self.assertEqual(clock.now, beijing("2026-11-13", 10, 6))
        self.assertEqual(sum(posts_round(path) for _, path, _ in opener.calls), 1)
        events = [json.loads(line)["event"] for line in output.getvalue().splitlines()]
        self.assertEqual(events, ["feed_failed", "round"])

    def test_resident_restart_skips_an_already_committed_slot(self):
        opener = FakeOpener(get={"/rounds?limit=1": [
            {"started_at": "2026-11-13T02:03:05+00:00"}
        ]})
        clock = AdvancingClock(beijing("2026-11-13", 10, 4))
        config = make_config(opener, clock=clock, sleep=clock.sleep, max_rounds=1)
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            self.assertEqual(loop.run_loop(config, log=log), 0)
        self.assertEqual(clock.now, beijing("2026-11-13", 10, 6))
        self.assertEqual(config.feed_builder.call_count, 1)
        self.assertEqual(sum(posts_round(path) for _, path, _ in opener.calls), 1)
        self.assertIn("startup_slot_already_committed", output.getvalue())

    def test_resident_startup_46_seconds_before_boundary_waits_for_the_slot(self):
        clock = AdvancingClock(beijing("2026-11-13", 10, 41, 14))
        opener = FakeOpener()
        sleep = mock.Mock(side_effect=clock.sleep)
        config = make_config(opener, clock=clock, sleep=sleep, max_rounds=1)
        scan_starts = []

        def slow_feed(*args, **kwargs):
            scan_starts.append(clock.now)
            clock.sleep(55)  # An immediate round would cross 10:42.
            stamp = clock.now.isoformat()
            return {**snapshot(), "quote_time": stamp, "fetched_at": stamp}

        config.feed_builder.side_effect = slow_feed
        with loop.Log(None, stdout=io.StringIO()) as log:
            self.assertEqual(loop.run_loop(config, log=log), 0)
        sleep.assert_called_once_with(46.0)
        self.assertEqual(scan_starts, [beijing("2026-11-13", 10, 42)])
        rounds = [body["round_id"] for _, url, body in opener.calls if posts_round(url)]
        self.assertEqual(rounds, ["2026-11-13-104255"])

    def test_once_reports_feed_failure_without_posting_or_sleeping(self):
        opener = FakeOpener()
        sleep = mock.Mock()
        config = make_config(opener, once=True, sleep=sleep,
                             feed_result=loop.feed.FeedError("batch unavailable"))
        with loop.Log(None, stdout=io.StringIO()) as log:
            self.assertEqual(loop.run_loop(config, log=log), 1)
        self.assertEqual(opener.calls, [])
        sleep.assert_not_called()

    def test_outside_session_skips_feed_and_kernel(self):
        opener = FakeOpener()
        config = make_config(
            opener, clock=Clock([beijing("2026-11-14", 10, 0)]),  # Saturday
            max_rounds=1)
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            loop.run_loop(config, log=log)
        self.assertEqual(opener.calls, [])
        self.assertEqual(config.feed_builder.call_count, 0)
        self.assertIn("outside_session", output.getvalue())

    def test_lunch_break_and_early_morning_are_outside_session(self):
        before = beijing("2026-11-13", 9, 29)
        lunch = beijing("2026-11-13", 12, 0)
        morning = beijing("2026-11-13", 10, 0)
        self.assertFalse(loop.in_session(before, time_cls(15, 0)))
        self.assertFalse(loop.in_session(lunch, time_cls(15, 0)))
        self.assertTrue(loop.in_session(morning, time_cls(15, 0)))

    def test_sleeps_to_next_three_minute_boundary_not_fixed_interval(self):
        """Boundary alignment is a property of the sleep computation itself.

        Driving the whole loop across a session would mostly measure how many
        times a mock was called; the behaviour we care about is that the wait is
        "time to the next 3-minute mark", not a flat 180 s.
        """
        cases = [
            (beijing("2026-11-13", 10, 3, 5), 175.0),
            # Never 0: sitting exactly on a boundary must still advance time,
            # otherwise the loop re-polls the same instant forever.
            (beijing("2026-11-13", 10, 6, 0), 180.0),
            (beijing("2026-11-13", 10, 4, 30), 90.0),
        ]
        for now, expected in cases:
            self.assertAlmostEqual(
                loop.seconds_to_next_boundary(now, 180), expected, places=3,
                msg=f"at {now.isoformat()}")

    def test_a_round_crossing_a_boundary_does_not_immediately_scan_again(self):
        # Exactly 60 seconds left still permits startup; an unusually slow
        # round then crosses the next boundary and must not run twice.
        clock = AdvancingClock(beijing("2026-11-13", 10, 2))
        scan_starts = []
        opener = FakeOpener()
        config = make_config(opener, clock=clock, sleep=clock.sleep, max_rounds=2)

        def slow_feed(*args, **kwargs):
            scan_starts.append(clock.now)
            clock.sleep(95)
            quote_time = clock.now.isoformat()
            return {**snapshot(), "quote_time": quote_time, "fetched_at": quote_time}

        config.feed_builder.side_effect = slow_feed
        with loop.Log(None, stdout=io.StringIO()) as log:
            self.assertEqual(loop.run_loop(config, log=log), 0)
        self.assertEqual(scan_starts, [beijing("2026-11-13", 10, 2),
                                      beijing("2026-11-13", 10, 6)])

    def test_loop_stays_resident_after_the_close(self):
        """A closed market must not end the process.

        systemd runs this with Restart=always; returning at the close turns
        every closed-market minute into a start-exit cycle.
        """
        opener = FakeOpener(post={"/round": round_response(),
                                 "/evolve": {"preview": {"reason": "inert"}}})
        # Stop shortly after the close: the assertion is "slept across the
        # close", not "ran the next session".
        clock = AdvancingClock(beijing("2026-11-13", 14, 57),
                              stop_at=beijing("2026-11-13", 15, 5))
        sleeps = []
        config = make_config(
            opener, feed_result=[snapshot()] * 2000, clock=clock,
            sleep=lambda seconds: (sleeps.append(seconds), clock.sleep(seconds)))
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            with self.assertRaises(SimulationOver):
                loop.run_loop(config, log=log)
        waits = [value for value in sleeps if value > 3600.0]
        self.assertTrue(waits, "must sleep across the close, not exit")
        self.assertIn("waiting_for_open", output.getvalue())
        evolve_calls = [call for call in opener.calls
                        if call[1].endswith("/v2/live/evolve")]
        self.assertEqual(len(evolve_calls), 1,
                         "one proposal for the closed day")

    def test_prompt_names_the_fields_rust_consumes(self):
        # A model that answers with its own invented schema is silently
        # fail-closed. The prompt has to name the exact top-level keys the
        # kernel parses, or AI "involvement" is just an unused LLM call.
        prompt = loop.LIVE_SYSTEM_PROMPT
        for field in ("confidence", "bias", "entry_delta", "weight_tilt_bps",
                      "blocked_symbols", "suggestions", "reason"):
            self.assertIn('"' + field + '"', prompt)
        self.assertIn("不要输出 slot_recommendations", prompt)


class ModelJsonRepairTests(unittest.TestCase):
    """A fenced or truncated completion must not silently drop the whole round."""

    def test_plain_object_parses(self):
        self.assertEqual(loop._parse_model_json('{"bias": 5}'), {"bias": 5})

    def test_json_fence_is_stripped(self):
        fenced = '```json\n{"bias": -3, "confidence": 70}\n```'
        self.assertEqual(loop._parse_model_json(fenced),
                         {"bias": -3, "confidence": 70})

    def test_truncated_object_keeps_complete_fields(self):
        # The exact failure seen in production: cut mid-value at 1155 chars.
        truncated = '{"confidence": 78, "bias": -28, "entry_delta": 15, "rea'
        parsed = loop._parse_model_json(truncated)
        self.assertEqual(parsed["confidence"], 78)
        self.assertEqual(parsed["bias"], -28)
        self.assertNotIn("rea", parsed)

    def test_truncated_nested_arrays_are_dropped_not_fabricated(self):
        # The array is cut mid-element. Keeping the incomplete field would
        # invent a symbol; dropping it leaves Rust to treat the field as
        # absent, which is the fail-closed behaviour.
        truncated = '{"confidence": 60, "blocked_symbols": ["600000.SH", "000'
        parsed = loop._parse_model_json(truncated)
        self.assertEqual(parsed["confidence"], 60)
        self.assertNotIn("blocked_symbols", parsed)

    def test_unrecoverable_text_still_raises(self):
        with self.assertRaises(ValueError):
            loop._parse_model_json("not json at all")


class DigestVisibilityTests(unittest.TestCase):
    """The observer must see the market it is judging.

    Before this, the digest said only "positions: 3" and gave no candidate at
    all. The model had nothing to point at, so every round it produced a
    blanket risk-off verdict (bias -12..-45, entry_delta +12..+30 on 37 of 37
    rounds) and the account stopped trading. These tests pin the facts the
    observer now receives — and that absent data is never invented.
    """

    def _quote(self, symbol, price, prev, *, high=None, low=None, name=None,
               closes=None):
        q = {
            "symbol": symbol,
            "price_cents": price,
            "prev_close_cents": prev,
            "tradable": True,
        }
        if high is not None:
            q["high_cents"] = high
        if low is not None:
            q["low_cents"] = low
        if name is not None:
            q["name"] = name
        if closes is not None:
            q["trailing_closes"] = closes
        return q

    def test_ranked_candidates_are_ordered_by_strength(self):
        quotes = [
            self._quote("000001.SZ", 1_000, 1_000, high=1_010, low=990),
            self._quote("600000.SH", 1_050, 1_000, high=1_055, low=998),
            self._quote("600001.SH", 960, 1_000, high=1_005, low=955),
        ]
        ranked = loop.ranked_candidates(quotes)
        self.assertEqual(len(ranked), 3)
        symbols = [item["symbol"] for item in ranked]
        self.assertEqual(symbols[0], "600000.SH", "the +5% mover ranks first")
        self.assertEqual(symbols[-1], "600001.SH", "the -4% mover ranks last")
        self.assertEqual(ranked[0]["momentum_bps"], 500)
        self.assertLess(ranked[-1]["momentum_bps"], 0)

    def test_a_candidate_without_a_previous_close_is_skipped(self):
        quotes = [
            {"symbol": "600000.SH", "price_cents": 1_050, "tradable": True},
            self._quote("000001.SZ", 1_010, 1_000),
        ]
        ranked = loop.ranked_candidates(quotes)
        self.assertEqual([item["symbol"] for item in ranked], ["000001.SZ"])

    def test_absent_components_are_omitted_not_zeroed(self):
        # No high/low and no history: the entry must simply not carry those
        # keys, so a reader can tell "unknown" from "was zero".
        ranked = loop.ranked_candidates([self._quote("600000.SH", 1_010, 1_000)])
        entry = ranked[0]
        self.assertEqual(entry["momentum_bps"], 100)
        self.assertNotIn("position_in_range_bps", entry)
        self.assertNotIn("amplitude_bps", entry)
        self.assertNotIn("trend_5d_bps", entry)
        self.assertNotIn("name", entry)

    def test_digest_shows_only_observed_limit_distance_and_bps_amplitude(self):
        quotes = [
            {**self._quote("600000.SH", 1100, 1000, high=1100, low=1000),
             "limit_up_cents": 1100},
            self._quote("000001.SZ", 1040, 1000, high=1040, low=1000),
        ]
        digest = loop.market_digest({"quotes": quotes},
                                    account={"as_of_round_id": "2026-11-19-145709"},
                                    trades=[])
        first, second = digest["ranked_candidates"]
        self.assertEqual(first["distance_to_limit_up_bps"], 0)
        self.assertNotIn("distance_to_limit_up_bps", second)
        self.assertEqual(digest["average_amplitude_bps"], 700)
        self.assertEqual(digest["account_as_of_round_id"], "2026-11-19-145709")

    def test_candidates_are_capped(self):
        quotes = [
            self._quote("%06d.SZ" % i, 1_000 + i, 1_000) for i in range(60)
        ]
        self.assertEqual(len(loop.ranked_candidates(quotes)), loop.DIGEST_CANDIDATES)

    def test_held_positions_carry_symbol_and_live_pnl(self):
        account = {
            "positions": [
                {
                    "symbol": "600000.SH",
                    "name": "浦发银行",
                    "slot": "steady",
                    "quantity": 300,
                    "sellable_quantity": 0,
                    "avg_cost_cents": 1_000,
                    "last_price_cents": 1_080,
                },
                {
                    "symbol": "000001.SZ",
                    "slot": "aggressive",
                    "quantity": 100,
                    "sellable_quantity": 100,
                    "avg_cost_cents": 1_000,
                    # no live price yet -> no pnl key, never a zero
                },
            ]
        }
        account["positions"][1]["last_price_cents"] = 1050  # stale ledger mark
        held = loop.held_positions(account, [
            self._quote("600000.SH", 1_120, 1_000),
            {**self._quote("000001.SZ", 1_100, 1_000), "tradable": False},
        ])
        self.assertEqual([item["symbol"] for item in held], ["600000.SH", "000001.SZ"])
        self.assertEqual(held[0]["pnl_bps"], 1200)
        self.assertEqual(held[0]["mark_source"], "current_snapshot")
        self.assertEqual(held[0]["name"], "浦发银行")
        self.assertNotIn("pnl_bps", held[1])
        self.assertNotIn("last_price_cents", held[1])

    def test_nontradable_quote_does_not_enter_ai_breadth_or_candidates(self):
        quotes = [{"symbol": "600000.SH", "price_cents": 1100, "prev_close_cents": 1000,
                   "high_cents": 1100, "low_cents": 1000, "tradable": False},
                  {"symbol": "000001.SZ", "price_cents": 900, "prev_close_cents": 1000,
                   "high_cents": 1000, "low_cents": 900, "tradable": True}]
        digest = loop.market_digest({"quotes": quotes}, account={}, trades=[])
        self.assertEqual(digest["change_distribution"], {"up": 0, "down": 1, "flat": 0})
        self.assertEqual([row["symbol"] for row in digest["ranked_candidates"]], ["000001.SZ"])

    def test_digest_takes_newest_fills_from_descending_kernel_list(self):
        trades = [{"round_id": f"r-{n}", "symbol": "600000.SH"}
                  for n in range(12, 0, -1)]
        digest = loop.market_digest({"quotes": []}, account={}, trades=trades)
        self.assertEqual([fill["round_id"] for fill in digest["recent_trades"]],
                         [f"r-{n}" for n in range(12, 4, -1)])

    def test_compact_digest_keeps_only_the_shortlist_holdings_and_flagged_rows(self):
        quotes = [self._quote(f"600{i:03}.SH", 1_000 + i, 1_000)
                  for i in range(1, 81)]
        held_symbol, trap_symbol = "000001.SZ", "000002.SZ"
        quotes.extend([
            self._quote(held_symbol, 940, 1_000, high=940, low=920),
            {**self._quote(trap_symbol, 930, 1_000, high=1_000, low=920), "open_cents": 930},
            self._quote("600999.SH", 1_100, 1_000, high=1_100, low=1_000),
        ])
        account = {
            "slots": [{"slot": "steady", "cash_cents": 10_000}],
            "positions": [{"slot": "steady", "symbol": held_symbol,
                           "quantity": 100, "avg_cost_cents": 1_000}],
        }
        trades = [{"symbol": "000003.SZ", "side": "sell", "reason": "hard_stop"}]
        full = loop.market_digest(snapshot(quotes=quotes), account=account, trades=trades)
        fast = loop.market_digest(snapshot(quotes=quotes), account=account, trades=trades,
                                  compact=True)
        self.assertEqual((full["ai_track"], fast["ai_track"]), ("full", "fast"))
        self.assertEqual(len(fast["ranked_candidates"]), 10)
        self.assertEqual(fast["ranked_candidates"], full["ranked_candidates"][:10])
        rows = [row[0] for row in fast["market_table"]["rows"]]
        self.assertEqual(rows[:10], [row["symbol"] for row in fast["ranked_candidates"]])
        self.assertCountEqual(rows[10:], [held_symbol, trap_symbol])
        self.assertGreaterEqual(len(full["market_table"]["rows"]), 80)
        self.assertLess(len(json.dumps(fast)), len(json.dumps(full)) / 2)
        self.assertIn("slot_candidates", full)
        self.assertNotIn("slot_candidates", fast)
        for key in ("market_sentiment", "held_positions", "slots",
                    "recent_trades", "recent_bull_trap_lessons"):
            self.assertTrue(fast[key], key)
            self.assertEqual(fast[key], full[key])
        self.assertEqual(fast["market_sentiment"]["touched_limit_up_count"], 1)

    def test_full_market_table_caps_the_head_but_keeps_holdings_and_traps(self):
        quotes = [self._quote(f"600{i:03}.SH", 1_030, 1_000) for i in range(420)]
        held_symbol, trap_symbol = "000001.SZ", "000002.SZ"
        quotes.extend([
            self._quote(held_symbol, 940, 1_000),
            {**self._quote(trap_symbol, 930, 1_000, high=1_000, low=920), "open_cents": 930},
        ])
        account = {"positions": [{"slot": "steady", "symbol": held_symbol,
                                  "quantity": 100, "avg_cost_cents": 1_000}]}
        table = loop.market_digest(snapshot(quotes=quotes), account=account,
                                   trades=[])["market_table"]
        self.assertEqual(table["ranked_rows"], 200)
        self.assertCountEqual([row[0] for row in table["rows"][200:]],
                              [held_symbol, trap_symbol])

    def test_compact_table_stays_small_when_the_whole_market_is_flagged(self):
        quotes = [{**self._quote(f"600{i:03}.SH", 990, 1_000, high=1_050, low=980),
                   "open_cents": 1_000} for i in range(80)]
        full = loop.market_digest(snapshot(quotes=quotes), account=None, trades=None)
        fast = loop.market_digest(snapshot(quotes=quotes), account=None, trades=None, compact=True)
        self.assertEqual(len(full["market_table"]["rows"]), 80)
        rows = fast["market_table"]["rows"]
        risk_column = fast["market_table"]["cols"].index("bull_trap_risk")
        self.assertGreater(len(rows), 10, "keep useful exceptions beyond the shortlist")
        self.assertLess(len(rows), 60, "a broad selloff must not bloat the fast digest")
        self.assertTrue(all(row[risk_column] >= 30 for row in rows))

    def test_the_digest_carries_names_and_positions_to_the_model(self):
        snapshot = {
            "quotes": [
                self._quote("600000.SH", 1_050, 1_000, high=1_055, low=998,
                            name="浦发银行"),
            ],
            "quote_time": "2026-11-16T10:00:00+08:00",
            "quote_time_estimated": True,
        }
        account = {
            "slots": [{"slot": "steady", "cash_cents": 1, "equity_cents": 2,
                       "positions": 1}],
            "positions": [
                {"symbol": "600000.SH", "slot": "steady", "quantity": 300,
                 "sellable_quantity": 0, "avg_cost_cents": 1_000,
                 "last_price_cents": 1_050},
            ],
        }
        digest = loop.market_digest(snapshot, account=account, trades=[])
        self.assertIn("ranked_candidates", digest)
        self.assertIn("held_positions", digest)
        self.assertEqual(digest["ranked_candidates"][0]["symbol"], "600000.SH")
        self.assertEqual(digest["ranked_candidates"][0]["name"], "浦发银行")
        self.assertEqual(digest["held_positions"][0]["pnl_bps"], 500)
        self.assertEqual(digest["held_positions"][0]["sellable_quantity"], 0)


class EmptyCompletionTests(unittest.TestCase):
    """A reasoning model can spend the whole budget thinking and emit nothing.

    Without this guard the round logged a bare JSONDecodeError and the operator
    could not tell an empty completion from a broken endpoint. The message must
    name finish_reason and the reasoning token count.
    """

    def _opener(self, payload):
        class FakeResponse:
            """A response that reads like a real one.

            `read` takes an optional length because the adapter now streams the
            body in bounded chunks (`_read_ai_response`) instead of calling
            `read()` with no argument; a stub that only accepts zero arguments
            turns every call into a TypeError the adapter reports as an empty
            completion.
            """

            def __init__(self, body):
                self._body = body

            def read(self, size=-1):
                if size is None or size < 0:
                    chunk, self._body = self._body, b""
                    return chunk
                chunk, self._body = self._body[:size], self._body[size:]
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def opener(request, timeout=None):
            return FakeResponse(json.dumps(payload).encode())

        return opener

    def test_an_empty_completion_names_the_real_cause(self):
        payload = {
            "choices": [{
                "message": {"content": ""},
                "finish_reason": "length",
            }],
            "usage": {"completion_tokens_details": {"reasoning_tokens": 700}},
        }
        events = []

        class CaptureLog:
            def emit(self, event, **fields):
                events.append((event, fields))

        result = loop.raw_advice(
            {"sample_count": 1},
            base_url="http://example.invalid/v1",
            api_key="k",
            model="m",
            opener=self._opener(payload),
            log=CaptureLog(),
        )
        self.assertIsNone(result)
        self.assertTrue(events)
        event, fields = events[-1]
        self.assertEqual(event, "ai_unavailable")
        reason = fields["reason"]
        self.assertIn("empty_completion", reason)
        self.assertIn("finish_reason=length", reason)
        self.assertIn("reasoning_tokens=700", reason)

    def test_a_whitespace_only_completion_is_treated_as_empty(self):
        payload = {
            "choices": [{"message": {"content": " "}, "finish_reason": "length"}],
        }
        events = []

        class CaptureLog:
            def emit(self, event, **fields):
                events.append((event, fields))

        result = loop.raw_advice(
            {"sample_count": 1},
            base_url="http://example.invalid/v1",
            api_key="k",
            model="m",
            opener=self._opener(payload),
            log=CaptureLog(),
        )
        self.assertIsNone(result)
        self.assertEqual(events[-1][0], "ai_unavailable")
        self.assertIn("empty_completion", events[-1][1]["reason"])

    def test_a_normal_answer_still_parses(self):
        payload = {
            "choices": [{
                "message": {"content": '{"bias": 5, "confidence": 70}'},
                "finish_reason": "stop",
            }],
        }
        result = loop.raw_advice(
            {"sample_count": 1},
            base_url="http://example.invalid/v1",
            api_key="k",
            model="m",
            opener=self._opener(payload),
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["raw_advice"]["bias"], 5)


class SummaryCompletenessTests(unittest.TestCase):
    """Every anti-trap field the prompt names must reach the model."""

    def snapshot(self):
        return {"quote_time": "2026-11-23T10:33:00+08:00", "quotes": [
            {"symbol": "600000.SH", "name": "示例", "price_cents": 1_000,
             "prev_close_cents": 990, "open_cents": 995, "high_cents": 1_010,
             "low_cents": 990, "limit_up_cents": 1_089, "limit_down_cents": 891,
             "volume": 100_000, "amount_cents": 100_000 * 1_002, "tradable": True,
             "trailing_closes": [900, 920, 950, 970, 990]},
        ]}

    def test_main_force_digest_states_and_missing_input_match_the_kernel(self):
        # price, open, high, low, VWAP price, pulse ratio, daily average
        cases = [
            ("distribution", 1_030, 1_034, 1_035, 1_005, 1_045, 30_000, None, -144),
            ("markup", 1_020, 1_010, 1_020, 995, 1_014, 12_000, None, 59),
            ("accumulation", 1_030, 1_034, 1_035, 1_005, 1_030, 12_000, None, 0),
            ("washout", 1_000, 1_000, 1_001, 999, 1_001, None, 100_000, -10),
            ("neutral", 1_000, 1_000, 1_001, 999, 1_001, None, None, -10),
            ("neutral", 1_030, 1_034, 1_035, None, 1_045, 30_000, None, -144),
            ("neutral", 1_030, 1_034, 1_035, 1_005, None, 30_000, None, None),
        ]
        account = {"positions": [{"symbol": "600000.SH", "avg_cost_cents": 1_000}]}
        for expected, price, open_c, high, low, vwap, pulse, avg, vwap_bps in cases:
            with self.subTest(expected=expected, price=price, low=low, vwap=vwap):
                q = {"symbol": "600000.SH", "price_cents": price, "prev_close_cents": 1_000,
                     "open_cents": open_c, "high_cents": high, "low_cents": low,
                     "volume": 95_000, "amount_cents": None if vwap is None else 95_000 * vwap,
                     "pulse_volume_ratio_bps": pulse, "avg_volume": avg}
                digest = loop.market_digest({"quotes": [q]}, account=account, trades=None)
                for key in ("held_positions", "ranked_candidates"):
                    row = digest[key][0]
                    self.assertEqual(row["main_force"], expected)
                    self.assertEqual(row.get("vwap_bps"), vwap_bps)
                    self.assertEqual(row.get("pulse_vol_x"), None if pulse is None else pulse / 10_000)
        q["prev_close_cents"] = 0
        digest = loop.market_digest({"quotes": [q]}, account=account, trades=None)
        self.assertNotIn("main_force", digest["held_positions"][0])
        self.assertNotIn("pulse_vol_x", digest["held_positions"][0])
        self.assertEqual(digest["ranked_candidates"], [])

    def test_candidates_carry_vwap_wick_and_trap_risk(self):
        digest = loop.market_digest(self.snapshot(), account=None, trades=None)
        candidate = digest["ranked_candidates"][0]
        self.assertEqual(candidate["vwap_distance_bps"], -20)
        self.assertIn("upper_wick_bps", candidate)
        self.assertIn("bull_trap_risk", candidate)
        self.assertEqual(digest["market_table"]["cols"][0], "symbol")
        row = digest["market_table"]["rows"][0]
        self.assertEqual(row[digest["market_table"]["cols"].index("vwap_distance_bps")], -20)

    def test_a_far_off_turnover_price_is_reported_unknown_not_a_huge_gap(self):
        snapshot = self.snapshot()
        snapshot["quotes"][0]["amount_cents"] *= 100
        candidate = loop.market_digest(snapshot, account=None, trades=None)["ranked_candidates"][0]
        self.assertNotIn("vwap_distance_bps", candidate)

    def test_vwap_keeps_fractional_cents_and_checks_recovered_volume_precision(self):
        snapshot = self.snapshot()
        quote = snapshot["quotes"][0]
        quote["amount_cents"] = 100_250_000
        quote["volume_recovery_bps"] = 60
        candidate = loop.market_digest(snapshot, account=None, trades=None)["ranked_candidates"][0]
        self.assertEqual(candidate["vwap_distance_bps"], -25)
        quote["volume_recovery_bps"] = 61
        candidate = loop.market_digest(snapshot, account=None, trades=None)["ranked_candidates"][0]
        self.assertNotIn("vwap_distance_bps", candidate)


from live_ai import digest_messages  # noqa: E402
import live_ai as ai  # noqa: E402


class SentimentLimitTests(unittest.TestCase):
    """A limit-up count must follow the published band, not a flat 9.5%."""

    def quote(self, symbol, price, prev, limit_up=None, limit_down=None):
        return {"symbol": symbol, "price_cents": price, "prev_close_cents": prev,
                "limit_up_cents": limit_up, "limit_down_cents": limit_down,
                "high_cents": price, "open_cents": prev, "tradable": True}

    def test_only_names_at_their_published_ceiling_are_counted(self):
        quotes = [self.quote("600001.SH", 1050, 1000, limit_up=1050),   # at ceiling
                  self.quote("600002.SH", 1040, 1000, limit_up=1050)]   # 4%, below
        self.assertEqual(ai.compute_market_sentiment(quotes)["limit_up_count"], 1)

    def test_standard_board_fallback_only_applies_without_a_published_limit(self):
        # With a published limit, the band decides; a 30% board name at +10% is
        # nowhere near its ceiling and must not be counted.
        quotes = [self.quote("830001.BJ", 1100, 1000, limit_up=1300)]
        result = ai.compute_market_sentiment(quotes)
        self.assertEqual(result["limit_up_count"], 0)
        # Without a published limit, compare against the board's estimated price.
        quotes = [self.quote("600003.SH", 1100, 1000),
                  self.quote("301001.SZ", 1199, 1000),
                  self.quote("920001.BJ", 1299, 1000)]
        result = ai.compute_market_sentiment(quotes)
        self.assertEqual(result["limit_up_count"], 1)

    def test_blown_limit_up_uses_the_peak_and_the_same_ceiling_as_the_seal(self):
        quotes = [
            self.quote("600001.SH", 1050, 1000, limit_up=1050),
            {**self.quote("600002.SH", 1040, 1000, limit_up=1050), "high_cents": 1050},
            # 1005 * 1.10 = 1105.5 cents; round to the 1106-cent tick.
            {**self.quote("600003.SH", 1060, 1005), "high_cents": 1106},
            {**self.quote("600004.SH", 1060, 1005), "high_cents": 1105},
            {**self.quote("920001.BJ", 1250, 1000, limit_up=1300), "high_cents": 1299},
            {**self.quote("600005.SH", 1060, 1000), "high_cents": 1100, "tradable": False},
        ]
        result = ai.compute_market_sentiment(quotes)
        self.assertEqual(result["limit_up_count"], 1)
        self.assertEqual(result["touched_limit_up_count"], 3)
        self.assertEqual(result["blown_limit_up_count"], 2)
        self.assertEqual(result["blown_limit_up_rate_bps"], 6667)
        self.assertGreater(result["surge_fade_count"], result["blown_limit_up_count"])

    def test_no_observed_touch_has_unknown_rate_not_zero(self):
        quote = self.quote("600001.SH", 1100, 1000, limit_up=1100)
        self.assertEqual(ai.compute_market_sentiment([quote])["blown_limit_up_rate_bps"], 0)
        del quote["high_cents"]
        result = ai.compute_market_sentiment([quote])
        self.assertEqual(result["touched_limit_up_count"], 0)
        self.assertEqual(result["blown_limit_up_count"], 0)
        self.assertIsNone(result["blown_limit_up_rate_bps"])
        self.assertEqual(result["limit_up_ladder"],
                         {"max_streak": 1, "multi_board_count": 0, "tiers": {}})
        result = ai.compute_market_sentiment([])
        self.assertIsNone(result["blown_limit_up_rate_bps"])
        self.assertEqual(result["limit_up_ladder"],
                         {"max_streak": 0, "multi_board_count": 0, "tiers": {}})

    def test_limit_up_ladder_counts_only_consecutive_prior_boards_for_sealed_names(self):
        quotes = [
            {**self.quote("600001.SH", 1320, 1200, limit_up=1320),
             "trailing_closes": [1000, 1100, 1000, 1095, 1200]},  # two, then a break
            {**self.quote("300001.SZ", 1578, 1315, limit_up=1578),
             "trailing_closes": [1000, 1100, 1315]},  # +10% is not a ChiNext board
            {**self.quote("688001.SH", 1434, 1195, limit_up=1434),
             "trailing_closes": [1000, 1195]},  # exactly +19.5%
            {**self.quote("920001.BJ", 1677, 1290, limit_up=1677),
             "trailing_closes": [1000, 1290]},  # exactly +29%
            {**self.quote("830001.BJ", 1676, 1289, limit_up=1676),
             "trailing_closes": [1000, 1289]},  # less than +29%
            {**self.quote("600002.SH", 1300, 1210, limit_up=1331), "high_cents": 1331,
             "trailing_closes": [1000, 1100, 1210]},  # touched but not sealed
        ]
        self.assertEqual(ai.compute_market_sentiment(quotes)["limit_up_ladder"],
                         {"max_streak": 3, "multi_board_count": 4, "tiers": {"2": 3, "3": 1}})


class PromptCacheShapeTests(unittest.TestCase):
    """A cached prefix is the whole point of a 160k-token round."""

    def digest(self):
        return {"quote_time": "2026-11-23T13:00:09+08:00", "sample_count": 5219,
                "market_table": {"cols": ["symbol"], "rows": [["600000.SH", 100]]},
                "slots": [{"slot": "steady"}], "held_positions": [],
                "recent_bull_trap_lessons": [], "account_as_of_round_id": "r1",
                "resident_memory": {"facts": ["do not name buys"]},
                "own_track_record": {"sessions": 7},
                "change_distribution": {"up": 1, "down": 2, "flat": 0}}

    def test_stable_block_is_identical_across_rounds_and_leads(self):
        first = ai.digest_messages("SYS", self.digest())
        second = ai.digest_messages("SYS", {**self.digest(), "quote_time": "13:03",
                                            "account_as_of_round_id": "r2"})
        self.assertEqual(first[0], second[0])
        self.assertNotEqual(first[1], second[1], "the volatile tail must change")
        payload = json.loads(first[1]["content"])
        self.assertEqual(list(payload)[0], "stable")
        self.assertIn("resident_memory", payload["stable"])
        self.assertEqual(json.loads(second[1]["content"])["stable"],
                         payload["stable"], "the cached prefix must be byte-identical")
        for per_round in ("market_table", "account_as_of_round_id",
                          "recent_bull_trap_lessons", "slots", "quote_time"):
            self.assertNotIn(per_round, payload["stable"],
                             f"{per_round} changes every round and breaks the prefix")

    def test_full_and_fast_share_the_exact_static_prefix(self):
        source = snapshot()
        full = ai.market_digest(source, account=None, trades=None)
        fast = ai.market_digest({**source, "quote_time": "13:03"}, account=None,
                                trades=None, compact=True)
        for digest in (full, fast):
            ai.attach_track_record(digest, {"by_regime": {"mixed": {"cases": 5}}})
            ai.attach_resident_memory(digest, "只用可核对的数据")
        first = ai.digest_messages(ai.LIVE_SYSTEM_PROMPT, full)
        second = ai.digest_messages(ai.LIVE_SYSTEM_PROMPT, fast)
        self.assertEqual(first[0], second[0])
        prefix_delimiter = b',"round":'
        self.assertEqual(first[1]["content"].encode().split(prefix_delimiter, 1)[0],
                         second[1]["content"].encode().split(prefix_delimiter, 1)[0])
        for messages, track in ((first, "full"), (second, "fast")):
            payload = json.loads(messages[1]["content"])
            self.assertEqual(payload["round"]["ai_track"], track)
            self.assertNotIn("ai_track", payload["stable"])
            self.assertNotIn("market_sentiment", payload["stable"])
            self.assertEqual(payload["round"]["market_sentiment"], full["market_sentiment"])


class PromptContractTests(unittest.TestCase):
    """The kernel adds entry_delta to the threshold, so the sign must be spelled
    out: a defensive round that returns a negative delta silently loosens the
    entry gate and buys more."""

    def test_prompt_states_the_direction_of_entry_delta(self):
        prompt = loop.LIVE_SYSTEM_PROMPT
        self.assertIn("正值提高开仓门槛", prompt)
        self.assertIn("负值降低门槛", prompt)
        self.assertIn("reason 说防守", prompt)

    def test_prompt_distinguishes_blown_limits_from_surge_fades_and_explains_ladder(self):
        for guidance in (
            "blown_limit_up_rate_bps 是真实炸板率（触及涨停后开板占比",
            "surge_fade_rate_bps（冲高回落占比）",
            "limit_up_ladder",
            "max_streak 是最高连板高度",
            "multi_board_count 是连板家数",
            "tiers 是各高度的家数",
        ):
            with self.subTest(guidance=guidance):
                self.assertIn(guidance, loop.LIVE_SYSTEM_PROMPT)

    def test_prompt_requests_adversarial_thesis_and_invalidation_in_cents(self):
        prompt = loop.LIVE_SYSTEM_PROMPT
        for field in ("bull_case", "bear_case", "invalidation_price_cents",
                      "main_force", "vwap_bps", "pulse_vol_x"):
            with self.subTest(field=field):
                self.assertIn(field, prompt)
        self.assertIn("buy/sell 必须附", prompt)
        self.assertIn("正整数，单位分", prompt)
        self.assertIn("缺失不编造", prompt)
        # The contract is in the stable system message, not only a local
        # constant that the model never receives.
        messages = ai.digest_messages(prompt, PromptCacheShapeTests().digest())
        self.assertEqual(messages[0], {"role": "system", "content": prompt})


class AdviceRetryTests(unittest.TestCase):
    empty = {"choices": [{"message": {"content": ""}, "finish_reason": "length"}],
             "usage": {"completion_tokens_details": {"reasoning_tokens": 2_000}}}
    good = {"choices": [{"message": {"content": '{"bias": 5, "confidence": 71}'},
                         "finish_reason": "stop"}]}

    def invoke(self, fixtures, *, model="deepseek-v4.1-flash", durations=()):
        events, sent = [], []
        responses = iter(fixtures)
        durations = iter(durations)
        now = 0.0

        class CaptureLog:
            def emit(self, event, **fields):
                events.append((event, fields))

        def opener(request, timeout=None):
            nonlocal now
            sent.append((json.loads(request.data), timeout))
            now += next(durations, 0)
            fixture = next(responses)
            if isinstance(fixture, Exception):
                raise fixture
            if isinstance(fixture, bytes):
                return io.BytesIO(fixture)
            return io.BytesIO(json.dumps(fixture).encode())

        result = loop.raw_advice({"sample_count": 3}, base_url="http://llm.invalid/v1",
                                 api_key="test", model=model, opener=opener,
                                 log=CaptureLog(), round_id="r1", monotonic=lambda: now)
        return result, sent, events

    def test_normal_response_uses_one_request_and_unchanged_first_payload(self):
        result, sent, events = self.invoke([self.good], durations=(7.06,))
        self.assertEqual(result, {"model": "deepseek-v4.1-flash",
                                  "raw_advice": {"bias": 5, "confidence": 71}})
        self.assertEqual([call[1] for call in sent], [30])
        self.assertEqual(sent[0][0]["thinking"], {"type": "disabled"})
        # 32 000 is a ceiling, not a cost: some gateway accounts ignore
        # `thinking: disabled` and spend 9-10k tokens on hidden reasoning before
        # the JSON, so a 1 200 cap returned an empty `content` and the round lost
        # its advice.
        self.assertEqual(sent[0][0]["max_tokens"], 32_000)
        self.assertEqual(json.loads(sent[0][0]["messages"][1]["content"]),
                         {"stable": {}, "round": {"sample_count": 3}})
        self.assertEqual(events[0], ("ai_completed", {"round_id": "r1", "attempts": 1,
                                                     "elapsed_ms": 7_060}))
        event, fields = events[-1]
        self.assertEqual(event, "ai_usage")
        self.assertEqual(fields["elapsed_ms"], 7_060)
        self.assertIsNone(fields["total_tokens"])

    def test_empty_retry_drops_the_switch_and_widens_the_budget(self):
        result, sent, events = self.invoke([self.empty, self.good], durations=(7.06, 3.84))
        self.assertEqual(result["raw_advice"], {"bias": 5, "confidence": 71})
        self.assertEqual([call[1] for call in sent], [30, 15])
        self.assertEqual(sent[0][0]["thinking"], {"type": "disabled"})
        self.assertNotIn("thinking", sent[1][0])
        # The retry keeps the same ceiling: the reason the first attempt came
        # back empty is usually hidden reasoning, and a smaller cap on the retry
        # would only fail the same way.
        self.assertEqual(sent[1][0]["max_tokens"], 32_000)
        self.assertEqual(sent[1][0]["messages"], sent[0][0]["messages"])
        self.assertEqual([event for event, _ in events],
                         ["ai_usage", "ai_retry", "ai_completed", "ai_usage"])
        self.assertTrue(all(fields["round_id"] == "r1" for _, fields in events))
        self.assertEqual(events[0][1]["reasoning_tokens"], 2_000)
        self.assertIn("reasoning_tokens=2000", events[1][1]["reason"])
        self.assertEqual(events[-2][1]["attempts"], 2)
        self.assertEqual(events[-2][1]["elapsed_ms"], 10_900)

    def test_second_failure_deterministically_returns_no_advice(self):
        result, sent, events = self.invoke([self.empty, self.empty], durations=(7.06, 3.84))
        self.assertIsNone(result)
        self.assertEqual(len(sent), 2)
        self.assertEqual([event for event, _ in events],
                         ["ai_usage", "ai_retry", "ai_usage", "ai_unavailable"])
        self.assertEqual(events[-1][1]["attempts"], 2)
        self.assertIn("empty_completion", events[-1][1]["reason"])

    def test_network_parse_and_other_models_keep_the_single_request_path(self):
        for fixture, model in ((TimeoutError("gateway timeout"), "deepseek-v4.1-flash"),
                               (b"not json", "deepseek-v4.1-flash"),
                               (self.empty, "other-model")):
            with self.subTest(model=model, fixture=type(fixture).__name__):
                result, sent, events = self.invoke([fixture], model=model)
                self.assertIsNone(result)
                self.assertEqual([call[1] for call in sent], [30])
                self.assertEqual(events[-1][0], "ai_unavailable")

    def test_empty_or_malformed_usage_never_throws_or_retries(self):
        for usage in (None, [], {}, {"completion_tokens_details": None},
                      {"completion_tokens_details": []},
                      {"completion_tokens_details": {"reasoning_tokens": True}},
                      {"completion_tokens_details": {"reasoning_tokens": -1}},
                      {"completion_tokens_details": {"reasoning_tokens": "2000"}}):
            with self.subTest(usage=usage):
                result, sent, events = self.invoke([{**self.empty, "usage": usage}])
                self.assertIsNone(result)
                self.assertEqual(len(sent), 1)
                self.assertEqual(events[-1][0], "ai_unavailable")
                self.assertIn("reasoning_tokens=None", events[-1][1]["reason"])

    def test_fallback_shares_the_remaining_budget_or_is_skipped(self):
        _, sent, _ = self.invoke([self.empty, self.good], durations=(36.0, 1.0))
        self.assertEqual([call[1] for call in sent], [30, 9])
        result, sent, events = self.invoke([self.empty], durations=(45.0,))
        self.assertIsNone(result)
        self.assertEqual(len(sent), 1)
        self.assertEqual(events[-1][0], "ai_unavailable")
        self.assertEqual(events[-1][1]["attempts"], 1)
        # One label for "the round had no budget left for another attempt";
        # it used to be `reasoning_retry_budget_exhausted`, which described the
        # mechanism rather than the outcome.
        self.assertEqual(events[-1][1]["reason"], "fallback_budget_exhausted")

    def test_usage_is_recorded_per_attempt_without_response_or_credentials(self):
        initial = {**self.empty, "usage": {
            "prompt_tokens": 1200, "completion_tokens": 2000, "total_tokens": 3200,
            "completion_thinking_tokens": 2000, "prompt_cache_hit_tokens": 1024,
            "other": "private provider data",
        }}
        recovered = {**self.good, "usage": {
            "input_tokens": 1200, "output_tokens": 70,
            "completion_tokens_details": {"reasoning_tokens": 0},
            "prompt_tokens_details": {"cached_tokens": 800},
        }}
        result, sent, events = self.invoke([initial, recovered], durations=(7, 4))
        self.assertIsNotNone(result)
        self.assertEqual(len(sent), 2)
        usage = [fields for event, fields in events if event == "ai_usage"]
        # `ai_source` was added so a round can say which path answered: the
        # kernel path and the direct fallback were previously indistinguishable
        # in the usage log.
        self.assertEqual(usage, [
            {"round_id": "r1", "attempt": 1, "model": "deepseek-v4.1-flash",
             "ai_source": "direct",
             "status": "empty_completion", "elapsed_ms": 7000,
             "prompt_tokens": 1200, "completion_tokens": 2000, "total_tokens": 3200,
             "reasoning_tokens": 2000, "cached_prompt_tokens": 1024},
            {"round_id": "r1", "attempt": 2, "model": "deepseek-v4.1-flash",
             "ai_source": "direct",
             "status": "completed", "elapsed_ms": 4000,
             "prompt_tokens": 1200, "completion_tokens": 70, "total_tokens": None,
             "reasoning_tokens": 0, "cached_prompt_tokens": 800},
        ])
        _, _, events = self.invoke([TimeoutError("secret detail")])
        fields = next(fields for event, fields in events if event == "ai_usage")
        self.assertEqual(fields["status"], "request_error")
        self.assertIsNone(fields["prompt_tokens"])
        self.assertNotIn("secret detail", str(events))

    def test_round_submits_recovered_advice_once(self):
        fixtures = iter((self.empty, self.good))
        provider_calls = []
        kernel_opener = FakeOpener(
            get={"/account": {}, "/trades": []},
            # The kernel declines without a provider-shaped reason, which is what
            # lets the scheduler fall back to the direct path and retry.
            post={"/round": round_response(),
                  "/settings/ai-advice": {"ok": False, "error": "empty_content"}})

        def opener(request, timeout=None):
            if request.full_url.endswith("/chat/completions"):
                provider_calls.append(json.loads(request.data))
                return io.BytesIO(json.dumps(next(fixtures)).encode())
            return kernel_opener(request, timeout=timeout)

        config = make_config(opener, ai_on=True)
        with loop.Log(None, stdout=io.StringIO()) as log:
            self.assertTrue(loop.run_round(
                config=config, kernel=loop.Kernel(config.api, opener=opener),
                log=log, state=loop.RoundState(), snapshot=config.feed_builder()))
        self.assertEqual(len(provider_calls), 2)
        posts = [call[2] for call in kernel_opener.calls
                 if posts_round(call[1])]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["advice"], {
            "model": config.llm_model, "raw_advice": {"bias": 5, "confidence": 71}})


class NewsWatchScopeTests(unittest.TestCase):
    """The comment said "holdings plus what the ranking surfaced", but only the
    holdings were passed. A candidate could therefore be bought on a round whose
    news block never looked at it."""

    def setUp(self):
        # The enrichment backoff is module state; do not let one test's
        # deliberately failed block hide the next test's call.
        loop._enrichment_skip.clear()

    def digest(self, held, ranked):
        return {
            "held_positions": [{"symbol": symbol} for symbol in held],
            "ranked_candidates": [{"symbol": symbol} for symbol in ranked],
        }

    def test_candidates_join_the_watch_list_alongside_holdings(self):
        held, candidates = loop.news_watch_scope(
            self.digest(["600000.SH"], ["002242.SZ", "300750.SZ"]))
        self.assertEqual(held, ["600000.SH"])
        self.assertEqual(candidates, ["002242.SZ", "300750.SZ"])
        self.assertEqual(held + candidates,
                         ["600000.SH", "002242.SZ", "300750.SZ"])

    def test_a_held_name_is_not_repeated_in_the_candidate_list(self):
        held, candidates = loop.news_watch_scope(
            self.digest(["600000.SH"], ["600000.SH", "002242.SZ"]))
        self.assertEqual(held, ["600000.SH"])
        self.assertEqual(candidates, ["002242.SZ"])

    def test_the_candidate_list_is_capped_without_dropping_a_holding(self):
        ranked = [f"{i:06d}.SZ" for i in range(80)]
        held, candidates = loop.news_watch_scope(self.digest(["600000.SH"], ranked))
        self.assertEqual(len(candidates), loop.NEWS_CANDIDATE_LIMIT)
        self.assertEqual(held, ["600000.SH"], "holdings are never capped away")

    def test_the_round_passes_holdings_and_candidates_with_per_symbol_on_holdings(self):
        # Behavioural: run a real round with the AI path on and read what the
        # news transport was actually given.
        opener = FakeOpener(get={
            "/account": {"positions": [{"symbol": "600000.SH", "quantity": 100,
                                        "sellable_quantity": 100,
                                        "avg_cost_cents": 1000}]},
            "/trades": [],
        }, post={"/settings/ai-advice": {"ok": False}, "/round": round_response()})
        config = make_config(opener, ai_on=True,
                             feed_result=snapshot(quotes=[
                                 {"symbol": "600000.SH", "price_cents": 1010,
                                  "prev_close_cents": 1000, "high_cents": 1020,
                                  "low_cents": 990, "tradable": True},
                                 {"symbol": "002242.SZ", "price_cents": 1050,
                                  "prev_close_cents": 1000, "high_cents": 1055,
                                  "low_cents": 998, "tradable": True},
                             ]))
        seen = {}

        def fake_news(snapshot_, watch, *, per_symbol_watch=None):
            seen["watch"] = list(watch)
            seen["per_symbol"] = list(per_symbol_watch or [])
            return None

        with mock.patch.object(loop, "fetch_news_block", side_effect=fake_news), \
             mock.patch.object(loop, "fetch_heat_block", return_value=None), \
             mock.patch.object(loop, "fetch_northbound_block", return_value=None), \
             loop.Log(None, stdout=io.StringIO()) as log:
            self.assertTrue(loop.run_round(
                config=config, kernel=loop.Kernel(config.api, opener=opener),
                log=log, state=loop.RoundState(), snapshot=config.feed_builder()))
        self.assertIn("002242.SZ", seen["watch"], "a ranked candidate must be covered")
        self.assertIn("600000.SH", seen["watch"])
        self.assertEqual(seen["per_symbol"], ["600000.SH"],
                         "the slow per-symbol request stays on the holdings")

    def test_an_unreadable_account_still_watches_the_ranked_names(self):
        opener = FakeOpener(get={"/trades": []},
                            post={"/settings/ai-advice": {"ok": False},
                                  "/round": round_response()},
                            fail_get=("/account",))
        config = make_config(opener, ai_on=True)
        seen = {}

        def fake_news(snapshot_, watch, *, per_symbol_watch=None):
            seen["watch"] = list(watch)
            seen["per_symbol"] = list(per_symbol_watch or [])
            return None

        with mock.patch.object(loop, "fetch_news_block", side_effect=fake_news), \
             mock.patch.object(loop, "fetch_heat_block", return_value=None), \
             mock.patch.object(loop, "fetch_northbound_block", return_value=None), \
             loop.Log(None, stdout=io.StringIO()) as log:
            loop.run_round(config=config, kernel=loop.Kernel(config.api, opener=opener),
                           log=log, state=loop.RoundState(),
                           snapshot=config.feed_builder())
        self.assertEqual(len(seen["watch"]), 2, "both ranked names are watched")
        self.assertEqual(seen["per_symbol"], [], "no holdings, no per-symbol request")


class OptionalEnrichmentTests(unittest.TestCase):
    """A dead optional endpoint must stop costing every round."""

    def setUp(self):
        loop._enrichment_skip.clear()

    def test_a_failed_block_is_skipped_for_the_cooldown(self):
        work = mock.Mock(return_value=None)
        self.assertIsNone(loop.optional_block("heat", work))
        self.assertIsNone(loop.optional_block("heat", work))
        self.assertEqual(work.call_count, 1,
                         "two dead 同花顺 endpoints paid 40s of every round")

    def test_a_working_block_is_fetched_every_round(self):
        work = mock.Mock(return_value={"items": [1]})
        self.assertEqual(loop.optional_block("news", work), {"items": [1]})
        loop.optional_block("news", work)
        self.assertEqual(work.call_count, 2)

    def test_the_block_is_tried_again_once_the_cooldown_expires(self):
        work = mock.Mock(return_value=None)
        loop.optional_block("heat", work)          # fails, parks 5 rounds
        for _ in range(loop.ENRICHMENT_SKIP_ROUNDS):
            self.assertIsNone(loop.optional_block("heat", work))
        loop.optional_block("heat", work)          # cooldown over: retried
        self.assertEqual(work.call_count, 2, "an outage must not be permanent")


CALENDAR_2026 = {
    "coverage_start": "2026-01-01", "coverage_end": "2026-12-31",
    "holidays": [{"name": "national_day", "start": "2026-10-01", "end": "2026-10-07"}],
}


class MarketCalendarTests(unittest.TestCase):
    """A weekday is not a trading day by default."""

    def setUp(self):
        self.calendar = loop.MarketCalendar([CALENDAR_2026])

    def run_once_at(self, at):
        opener = FakeOpener()
        config = make_config(opener, clock=Clock([at]), max_rounds=1)
        config.calendar = self.calendar
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            loop.run_loop(config, log=log)
        return opener, config, output.getvalue()

    def test_weekday_holiday_is_not_traded(self):
        opener, config, output = self.run_once_at(beijing("2026-10-05", 10, 3))  # Monday
        self.assertEqual(opener.calls, [], "a holiday posts no round")
        self.assertEqual(config.feed_builder.call_count, 0,
                         "a holiday fetches no frozen snapshot")
        self.assertIn("market_holiday", output)

    def test_day_outside_every_calendar_is_never_traded(self):
        opener, config, output = self.run_once_at(beijing("2027-01-04", 10, 3))
        self.assertEqual(opener.calls, [])
        self.assertEqual(config.feed_builder.call_count, 0)
        self.assertIn("calendar_coverage_missing", output,
                      "a missing calendar is reported, not guessed around")

    def test_next_open_skips_holidays_and_stops_at_coverage_end(self):
        self.assertEqual(
            loop.next_session_open(beijing("2026-09-30", 15, 30), SHANGHAI, self.calendar),
            beijing("2026-10-08", 9, 30))
        self.assertEqual(
            loop.next_session_open(beijing("2026-12-31", 15, 30), SHANGHAI, self.calendar),
            beijing("2027-01-01", 9, 30),
            "the walk stops on the first uncovered day so it is reported")

    def test_several_year_files_combine(self):
        nxt = {"coverage_start": "2027-01-01", "coverage_end": "2027-12-31",
               "holidays": [{"name": "new_year", "start": "2027-01-01", "end": "2027-01-03"}]}
        calendar = loop.MarketCalendar([CALENDAR_2026, nxt])
        self.assertEqual(calendar.day(beijing("2027-01-01", 10, 0)), "holiday")
        self.assertEqual(calendar.day(beijing("2027-01-04", 10, 0)), "trading")
        self.assertEqual(
            loop.next_session_open(beijing("2026-12-31", 15, 30), SHANGHAI, calendar),
            beijing("2027-01-04", 9, 30))

    def test_bundled_calendar_loads_by_default(self):
        paths = loop.default_calendar_paths()
        self.assertTrue(paths, "data/calendar-*.json must ship with the loop")
        calendar = loop.MarketCalendar.load(paths)
        self.assertEqual(calendar.day(beijing("2026-10-01", 10, 0)), "holiday")
        self.assertEqual(calendar.day(beijing("2026-11-25", 10, 0)), "trading")


class ConfigWiringTests(unittest.TestCase):
    def test_ai_cadence_defaults_and_cli_validation(self):
        parser = loop.build_parser()
        self.assertEqual(make_config(FakeOpener()).ai_cadence, 1)
        self.assertEqual(loop.config_from_args(parser.parse_args([])).ai_cadence, 3)
        self.assertEqual(loop.config_from_args(parser.parse_args(["--ai-cadence", "1"])).ai_cadence, 1)
        for invalid in ("0", "-1"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(loop.LoopError, "--ai-cadence"):
                loop.config_from_args(parser.parse_args(["--ai-cadence", invalid]))

    def test_cli_paths_reach_the_config_so_memory_can_refresh(self):
        """`refresh_memory` re-reads these; dropping them froze the card."""
        args = loop.build_parser().parse_args([
            "--ledger-db", "ledger.sqlite3", "--memory-root", "memory-root"])
        with mock.patch.object(loop, "load_track_record", return_value=None),              mock.patch.object(loop, "refresh_resident_block", return_value=None):
            config = loop.config_from_args(args)
        self.assertEqual(config.ledger_db, "ledger.sqlite3")
        self.assertEqual(config.memory_root, "memory-root")
        self.assertIsNotNone(config.calendar, "the bundled calendar is loaded by default")


class AiCostControlTests(unittest.TestCase):
    """A round that cannot use advice must not buy advice."""

    def test_unreachable_kernel_costs_no_llm_call(self):
        opener = FakeOpener(get={"/account": {}, "/trades": []},
                            post={"/round": round_response()},
                            fail_get=("/account", "/v2/health"))
        config = make_config(opener, ai_on=True)
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            posted = loop.run_round(
                config=config, kernel=loop.Kernel(config.api, opener=opener),
                log=log, state=loop.RoundState(),
                snapshot=config.feed_builder())
        self.assertFalse(posted)
        self.assertEqual([call for call in opener.calls
                          if "/chat/completions" in call[1]], [],
                         "no advice is bought for a round that cannot be posted")
        self.assertIn("kernel_unreachable", output.getvalue())

    def test_a_deadline_does_not_resend_the_same_prompt(self):
        """The kernel's own request may still be running; do not bill twice."""
        kernel_opener = FakeOpener(get={"/account": {}, "/trades": []},
                                   post={"/round": round_response()})
        provider_calls = []

        def slow(request, timeout=None):
            if request.full_url.endswith("/chat/completions"):
                provider_calls.append(request.full_url)
                return io.BytesIO(b'{"choices": [{"message": {"content": "{}"}}]}')
            return kernel_opener(request, timeout=timeout)

        config = make_config(slow, ai_on=True)
        with mock.patch.object(loop, "AI_DEADLINE_SECS", 0.001),              mock.patch.object(loop, "_with_deadline_result",
                              side_effect=lambda work, seconds=None, label=None:
                              (False, None, None)),              loop.Log(None, stdout=io.StringIO()) as log:
            loop.run_round(config=config, kernel=loop.Kernel(config.api, opener=slow),
                           log=log, state=loop.RoundState(),
                           snapshot=config.feed_builder())
        self.assertEqual(provider_calls, [],
                         "a timed-out kernel call must not be repeated directly")


class AiCadenceTests(unittest.TestCase):
    def setUp(self):
        self.account = {
            "cash_cents": 200_000, "equity_cents": 1_000_000,
            "positions": [{"symbol": "600000.SH", "quantity": 800, "last_price_cents": 1_000}],
        }
        self.advice = {"model": "test-model", "confidence": 95}
        self.settings_reply = {"ok": True, "advice": self.advice, "usage": {"total_tokens": 200}}
        self.opener = FakeOpener(get={"/account": self.account},
                                 post={"/settings/ai-advice": self.settings_reply})
        self.clock = AdvancingClock(beijing("2026-11-13", 10, 0))
        self.config = make_config(self.opener, clock=self.clock, ai_on=True, ai_cadence=3)
        self.kernel = loop.Kernel(self.config.api, opener=self.opener)
        self.state = loop.RoundState()
        self.enrich = self.enterContext(mock.patch.object(
            loop, "fetch_optional_blocks", return_value=dict.fromkeys(("news", "heat", "northbound"))))

    def run_at(self, hour, minute, *, price=1_000, trades=(), accepted=True, day="2026-11-13"):
        at = beijing(day, hour, minute)
        self.clock.now = at.astimezone(timezone.utc)
        raw = snapshot(quote_time=at.isoformat())
        raw["fetched_at"] = at.isoformat()
        raw["quotes"][0]["price_cents"] = price
        reply = round_response()
        reply.update(trades=list(trades), ai={"ok": accepted})
        reply["round"]["round_id"] = f"{day}-{at:%H%M%S}"
        self.opener.post["/round?summary=true"] = reply
        output = io.StringIO()
        with loop.Log(None, stdout=output) as log:
            self.assertTrue(loop.run_round(config=self.config, kernel=self.kernel, log=log,
                                           state=self.state, snapshot=raw))
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        return next(event for event in events if event["event"] == "round"), events

    def assert_fresh(self, result, trigger, *, track="full"):
        row, events = result
        self.assertEqual((row["ai_source"], row["ai_reused"], row["ai_trigger"]),
                         ("settings", False, trigger))
        self.assertEqual(row["ai_track"], track)
        self.assertEqual(sum(event["event"] == "ai_usage" for event in events), 1)

    def assert_cached(self, result):
        row, events = result
        self.assertEqual((row["ai_source"], row["ai_reused"], row["ai_trigger"], row["attempts"]),
                         ("cached", True, None, 0))
        self.assertEqual(row["ai_track"], "cached")
        self.assertFalse(any(event["event"] == "ai_usage" for event in events))

    def assert_ai_calls(self, count):
        model_calls = [url for _, url, _ in self.opener.calls
                       if url.endswith("/settings/ai-advice") or "/chat/completions" in url]
        self.assertEqual(len(model_calls), count)
        self.assertEqual(self.enrich.call_count, count)

    def test_quiet_rounds_send_cached_advice_without_scraping_or_calling_ai(self):
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assert_cached(self.run_at(10, 3))
        self.opener.fail_get.add("/settings")
        self.assert_cached(self.run_at(10, 6))
        self.assert_ai_calls(1)
        sent = [payload["advice"] for _, url, payload in self.opener.calls if posts_round(url)]
        self.assertEqual(sent, [self.advice] * 3)

    def test_disabling_ai_immediately_disables_cached_advice(self):
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assertIsNotNone(self.state.last_guardrail_advice)
        self.opener.get["/settings"] = {"ai_enabled": False}

        with mock.patch.object(self.kernel, "get", wraps=self.kernel.get) as get:
            row, _ = self.run_at(10, 3, accepted=False)

        get.assert_any_call("/v2/settings", timeout=2)
        self.assertEqual((row["ai_source"], row["ai_reused"], row["ai_track"]),
                         ("disabled", False, None))
        self.assertFalse(row["advice"])
        self.assertIsNone(self.opener.calls[-1][2]["advice"])
        self.assertIsNone(self.state.ai_cache)
        self.assertIsNone(self.state.full_ai_cache)
        self.assertIsNone(self.state.last_guardrail_advice)
        self.assert_ai_calls(1)

    def test_round_retries_without_advice_after_a_422(self):
        self.assert_fresh(self.run_at(10, 0), "initial")
        posted_payloads = []
        retry_cache = []
        real_post = self.kernel.post

        def post(path, payload, **kwargs):
            self.assertEqual(path, loop.ROUND_SUMMARY_PATH)
            posted_payloads.append(dict(payload))
            if len(posted_payloads) == 1:
                raise error
            retry_cache.append(self.state.ai_cache)
            return real_post(path, payload, **kwargs)

        with (HTTPError(loop.ROUND_SUMMARY_PATH, 422, "invalid advice", None, io.BytesIO()) as error,
              mock.patch.object(self.kernel, "post", side_effect=post)):
            row, events = self.run_at(10, 3, accepted=False)

        first, second = posted_payloads
        self.assertEqual(first["advice"], self.advice)
        self.assertEqual(second, {**first, "advice": None})
        self.assertEqual(retry_cache, [None])
        self.assertEqual((row["ai_source"], row["ai_reused"], row["advice"], row["post_attempts"]),
                         ("rejected_422", False, False, 2))
        rejected, = (event for event in events if event["event"] == "round_post_advice_rejected")
        self.assertEqual((rejected["round_id"], rejected["http_status"]), (first["round_id"], 422))
        self.assertIn("invalid advice", rejected["reason"])
        self.assertIn(first["round_id"], self.state.round_ids)
        self.assert_ai_calls(1)

    def test_cadence_refreshes_on_the_third_round_after_fresh_advice(self):
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assert_cached(self.run_at(10, 3))
        self.assert_cached(self.run_at(10, 6))
        new_advice = {"confidence": 99, "reason": "refresh"}
        self.opener.post["/settings/ai-advice"] = {**self.settings_reply, "advice": new_advice}
        self.assert_fresh(self.run_at(10, 9), "cadence")
        self.assert_cached(self.run_at(10, 12))
        self.assert_ai_calls(2)
        self.assertEqual(self.opener.calls[-1][2]["advice"], new_advice)

    def test_cadence_one_keeps_refreshing_even_when_the_market_is_quiet(self):
        self.config.ai_cadence = 1
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assert_fresh(self.run_at(10, 3), "cadence")
        self.assert_ai_calls(2)

    def test_trade_on_a_cached_round_refreshes_the_next_round(self):
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assert_cached(self.run_at(10, 3, trades=({"side": "buy"},)))
        self.assert_fresh(self.run_at(10, 6), "post_trade")
        self.assert_cached(self.run_at(10, 9))
        self.assert_ai_calls(2)

    def test_price_move_is_measured_from_last_fresh_advice_and_includes_150_bps(self):
        # A smaller position lets this test hit 1.5% without moving equity 0.8%.
        self.account["cash_cents"] = 900_000
        self.account["positions"][0]["quantity"] = 100
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assert_cached(self.run_at(10, 3, price=986))
        self.assert_fresh(self.run_at(10, 6, price=985), "price_move", track="fast")
        digests = [body for _, url, body in self.opener.calls if url.endswith("/settings/ai-advice")]
        self.assertEqual([digest["ai_track"] for digest in digests], ["full", "fast"])
        self.assert_ai_calls(2)

    def test_fast_advice_keeps_full_blocks_but_replaces_the_other_advice(self):
        full_only, shared, fast_only = "688262.SH", "600000.SH", "000001.SZ"
        full = {**self.advice, "blocked_symbols": [full_only, shared], "bias": -6,
                "suggestions": [{"symbol": "600519.SH", "slot": "steady", "side": "hold"}]}
        self.opener.post["/settings/ai-advice"] = {**self.settings_reply, "advice": full}
        self.assert_fresh(self.run_at(10, 0), "initial")
        fast = {"confidence": 91, "bias": -2, "entry_delta": 4, "weight_tilt_bps": -50,
                "suggestions": [], "reason": "new evidence", "blocked_symbols": [shared, fast_only]}
        self.opener.post["/settings/ai-advice"] = {**self.settings_reply, "advice": fast}
        self.assert_fresh(self.run_at(10, 3, price=980), "price_move", track="fast")
        self.assert_cached(self.run_at(10, 6, price=980))
        merged = {**fast, "blocked_symbols": [full_only, shared, fast_only]}
        sent = [body["advice"] for _, url, body in self.opener.calls if posts_round(url)]
        self.assertEqual(sent, [full, merged, merged])

    def test_fast_direct_fallback_preserves_full_blocks_and_raw_model_answer(self):
        self.opener.post["/settings/ai-advice"] = {"ok": False, "error": "empty_content"}
        self.opener.llm = {"confidence": 92, "blocked_symbols": ["688262.SH"]}
        first, _ = self.run_at(10, 0)
        self.assertEqual((first["ai_source"], first["ai_track"]), ("direct", "full"))
        fast = {"confidence": 91, "blocked_symbols": ["000001.SZ"], "reason": "updated"}
        self.opener.llm = fast
        second, _ = self.run_at(10, 3, price=980)
        self.assertEqual((second["ai_source"], second["ai_track"]), ("direct", "fast"))
        self.assertEqual(self.opener.calls[-1][2]["advice"],
                         {"model": self.config.llm_model, "raw_advice": fast,
                          "blocked_symbols": ["688262.SH", "000001.SZ"]})

    def test_full_advice_expires_at_fifteen_minutes_even_after_a_fast_refresh(self):
        self.config.ai_cadence = 20
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assert_fresh(self.run_at(10, 14, price=980), "price_move", track="fast")
        self.assert_fresh(self.run_at(10, 15, price=980), "cadence")
        self.assert_ai_calls(3)

    def test_price_move_uses_full_advice_after_five_rounds_even_before_fifteen_minutes(self):
        self.config.ai_cadence = 20
        self.assert_fresh(self.run_at(10, 0), "initial")
        for minute in range(1, 5):
            self.assert_fresh(self.run_at(10, minute, price=1_000 - 20 * minute),
                              "price_move", track="fast")
        self.assert_fresh(self.run_at(10, 5, price=900), "price_move")
        self.assert_ai_calls(6)

    def test_equity_move_uses_current_quotes_and_includes_80_bps(self):
        # 800 shares: a rise of 10 cents moves total equity exactly 8,000
        # cents on 1,000,000, even though the GET still shows the old equity.
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assert_cached(self.run_at(10, 3, price=1_009))
        self.assert_fresh(self.run_at(10, 6, price=1_010), "equity_move")
        self.assert_ai_calls(2)

    def test_changed_held_symbol_set_refreshes_without_waiting_for_cadence(self):
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.account["positions"][0]["symbol"] = "000001.SZ"
        self.assert_fresh(self.run_at(10, 3), "holdings_changed")
        self.assert_ai_calls(2)

    def test_shanghai_opening_and_closing_windows_override_cadence(self):
        self.config.zone = timezone.utc  # the AI windows are always Shanghai time
        self.config.ai_cadence = 20
        self.assert_fresh(self.run_at(9, 30), "initial")
        self.assert_fresh(self.run_at(9, 45), "session_window")
        self.assert_cached(self.run_at(9, 46))
        # Refresh the expired morning advice before testing the closing edge.
        self.assert_fresh(self.run_at(14, 36), "cadence")
        self.assert_cached(self.run_at(14, 39))
        self.assert_fresh(self.run_at(14, 40), "session_window")
        self.assert_fresh(self.run_at(15, 0), "session_window")
        self.assert_ai_calls(5)

    def test_advice_is_not_reused_on_the_next_trading_day_or_after_rejection(self):
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assert_cached(self.run_at(10, 3))
        self.assert_fresh(self.run_at(10, 0, day="2026-11-16", accepted=False), "initial")
        self.assert_fresh(self.run_at(10, 3, day="2026-11-16"), "initial")
        self.assert_ai_calls(3)

    def test_failed_post_trade_refresh_does_not_restore_old_advice(self):
        self.assert_fresh(self.run_at(10, 0, trades=({"side": "buy"},)), "initial")
        self.opener.post["/settings/ai-advice"] = {"ok": False, "disabled": True}
        row, _ = self.run_at(10, 3, accepted=False)
        self.assertEqual((row["ai_trigger"], row["advice"]), ("post_trade", False))
        self.opener.post["/settings/ai-advice"] = self.settings_reply
        self.assert_fresh(self.run_at(10, 6), "initial")
        self.assert_ai_calls(3)

    def test_transient_timeout_on_cadence_falls_back_to_guardrail_without_restoring_cache(self):
        self.settings_reply["advice"]["blocked_symbols"] = ["688262.SH", "002642.SZ"]
        self.settings_reply["advice"]["suggestions"] = [
            {"symbol": "600519.SH", "side": "buy", "score_delta": 5, "reason": "stale buy"}
        ]
        self.settings_reply["advice"]["entry_delta"] = 4
        self.assert_fresh(self.run_at(10, 0), "initial")
        self.assert_cached(self.run_at(10, 3))
        self.assert_cached(self.run_at(10, 6))
        # Cadence refresh at 10:09 times out transiently.
        self.opener.post["/settings/ai-advice"] = {
            "ok": False, "error": "ai_http_error: timeout: global",
        }
        row, events = self.run_at(10, 9)
        self.assertEqual(row["ai_trigger"], "cadence")
        self.assertEqual(row["ai_source"], "cached_guardrail")
        self.assertEqual(row["ai_track"], "cached_guardrail")
        self.assertTrue(row["ai_reused"])
        self.assertTrue(row["advice"])
        self.assertTrue(any(e["event"] == "ai_guardrail_fallback" for e in events))
        round_posts = [payload for _, url, payload in self.opener.calls if posts_round(url)]
        guardrail = round_posts[-1]["advice"]
        self.assertEqual(guardrail["blocked_symbols"], ["688262.SH", "002642.SZ"])
        self.assertEqual(guardrail["suggestions"], [])
        self.assertGreaterEqual(guardrail["entry_delta"], 10)
        self.assertLessEqual(guardrail["weight_tilt_bps"], -300)
        self.assertLessEqual(guardrail["bias"], 0)
        # Cache stays invalidated so the next round immediately forces a fresh call.
        self.opener.post["/settings/ai-advice"] = self.settings_reply
        self.assert_fresh(self.run_at(10, 12), "initial")

    def test_consecutive_timeouts_keep_the_guardrail_only_on_the_same_day(self):
        blocked = ["688262.SH"]
        self.advice.update(blocked_symbols=blocked, suggestions=[
            {"symbol": "600519.SH", "slot": "steady", "side": "buy"},
        ])
        self.assert_fresh(self.run_at(10, 0, trades=({"side": "buy"},)), "initial")
        self.opener.post["/settings/ai-advice"] = {
            "ok": False, "error": "ai_http_error: timeout: global",
        }
        for minute, trigger in ((3, "post_trade"), (6, "initial")):
            with self.subTest(minute=minute):
                row, _ = self.run_at(10, minute)
                self.assertEqual((row["ai_source"], row["ai_trigger"]),
                                 ("cached_guardrail", trigger))
                sent = self.opener.calls[-1][2]["advice"]
                self.assertIsNotNone(sent)
                self.assertEqual(sent["blocked_symbols"], blocked)
                self.assertEqual(sent["suggestions"], [])
                self.assertIsNone(self.state.ai_cache)

        row, _ = self.run_at(10, 0, day="2026-11-16", accepted=False)
        self.assertFalse(row["advice"])
        self.assertIsNone(self.opener.calls[-1][2]["advice"])
        self.assert_ai_calls(4)

    def test_fast_peer_disconnected_retries_settings_once_and_recovers(self):
        self.assert_fresh(self.run_at(9, 30), "initial")
        calls = {"n": 0}
        real_post = self.kernel.post

        def flaky_post(path, payload, **kwargs):
            if path == "/v2/settings/ai-advice":
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"ok": False, "error": "ai_http_error: io: Peer disconnected"}
            return real_post(path, payload, **kwargs)

        with mock.patch.object(self.kernel, "post", side_effect=flaky_post):
            row, events = self.run_at(9, 33)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(row["ai_source"], "settings")
        self.assertFalse(row["ai_reused"])
        self.assertTrue(row["advice"])
        self.assertTrue(any(e["event"] == "ai_settings_retry" for e in events))
        round_posts = [payload for _, url, payload in self.opener.calls if posts_round(url)]
        self.assertIsNotNone(round_posts[-1]["advice"])

    def test_held_positions_projects_t1_rollover_on_new_trading_day(self):
        account = {
            "as_of_round_id": "2026-12-03-145706",
            "positions": [
                {
                    "symbol": "688262.SH",
                    "slot": "steady",
                    "quantity": 200,
                    "sellable_quantity": 0,
                    "avg_cost_cents": 2610,
                    "updated_at": "2026-12-03T09:41:30+08:00",
                },
                {
                    "symbol": "000525.SZ",
                    "slot": "steady",
                    "quantity": 600,
                    "sellable_quantity": 0,
                    "avg_cost_cents": 580,
                    "updated_at": "2026-12-04T09:29:00+08:00",
                },
            ],
        }
        quotes = [
            {"symbol": "688262.SH", "price_cents": 3238, "prev_close_cents": 2800, "tradable": True},
            {"symbol": "000525.SZ", "price_cents": 580, "prev_close_cents": 550, "tradable": True},
        ]
        # Before first round of 2026-12-04 commits (as_of_round_id is yesterday):
        held_open = loop.held_positions(account, quotes, quote_day="2026-12-04")
        by_sym = {h["symbol"]: h["sellable_quantity"] for h in held_open}
        self.assertEqual(by_sym["688262.SH"], 200)
        # Same-day account after Round 1 commits: yesterday's rollover already happened,
        # today's new buy stays locked at 0.
        account_after_r1 = dict(account, as_of_round_id="2026-12-04-093003")
        held_r2 = loop.held_positions(account_after_r1, quotes, quote_day="2026-12-04")
        by_sym_r2 = {h["symbol"]: h["sellable_quantity"] for h in held_r2}
        self.assertEqual(by_sym_r2["688262.SH"], 200)
        self.assertEqual(by_sym_r2["000525.SZ"], 0)


if __name__ == "__main__":
    unittest.main()
