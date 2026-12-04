#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Transport-only scheduling for the intraday Rust paper kernel.

This script decides *when to send* a round, never *what to trade*. It has no
confidence floor, no score threshold, no bias limit, no symbol whitelist and no
order filter. The two scheduling skips are: outside configured session hours, and
an empty quote snapshot. Everything else, including AI advice validation,
clamping and fail-closed risk gates, belongs to ``/v2/live/round`` in Rust.

The trading day comes from the quote timestamp. The same-day capture time
identifies the scheduler round while the source observation time is retained
separately for freshness checks.
"""
from __future__ import annotations

import argparse
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, time as time_cls, timedelta, timezone
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import sys
import time
import threading
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_quote_feed as feed  # noqa: E402
from live_ai import (
    attach_hot,
    attach_northbound,
    attach_news,
    attach_resident_memory,
    attach_track_record,
    DIGEST_CANDIDATES, DIGEST_POSITIONS, LIVE_SYSTEM_PROMPT, MAX_FACTOR_BPS, RECENT_TRADES,
    Log, _parse_model_json, held_positions, json_line, market_digest,
    ranked_candidates, raw_advice,
)

DEFAULT_API = "http://127.0.0.1:8765"
DEFAULT_INTERVAL = 180
STARTUP_MIN_ROUND_WINDOW_SECS = 60
FULL_ADVICE_MAX_AGE = timedelta(minutes=15)
FULL_ADVICE_MAX_ROUND_GAP = 5
PULSE_VOLUME_WINDOW = 5
DEFAULT_CLOSE = "15:00"
DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_LOG_PATH = (Path(__file__).resolve().parent.parent
                    / "work" / "live" / "intraday-loop.log")
ROUND_SUMMARY_PATH = "/v2/live/round?summary=true"
MORNING_OPEN, MORNING_CLOSE = time_cls(9, 30), time_cls(11, 30)
# How many ranked candidates join the holdings in the news watch list. This
# only widens substring matching against the market wires already fetched, so
# it costs no extra request; the cap stops a broad-market digest from being
# dominated by candidates at the expense of the names actually held.
NEWS_CANDIDATE_LIMIT = 20
# How many held symbols get the (slower) per-symbol news request.
NEWS_PER_SYMBOL_LIMIT = 6
# Safety valve: if the clock never reaches a session after this many
# sleep-to-open cycles, exit and let the supervisor restart us.
MAX_CONSECUTIVE_WAITS = 5
AFTERNOON_OPEN, AFTERNOON_CLOSE = time_cls(13, 0), time_cls(15, 0)


class LoopError(Exception):
    """Configuration or transport failure requiring a clear CLI error."""


# ---- Scheduling clock (wall clock only: "when to run") --------------------

def parse_clock(value: str) -> time_cls:
    try:
        parts = value.split(":")
        if len(parts) != 2:
            raise ValueError("expected HH:MM")
        return time_cls(int(parts[0]), int(parts[1]))
    except ValueError as error:
        raise LoopError(f"invalid --close time {value!r}, expected HH:MM") from error


def load_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise LoopError(f"invalid --timezone {name!r}: {error}") from error


def local_now(now: Callable[[], datetime], zone: ZoneInfo) -> datetime:
    """Normalize injected clock readings; a naive reading is UTC, not local."""
    value = now()
    if not isinstance(value, datetime):
        raise LoopError("clock must return a datetime")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(zone)


def in_session(at: datetime, close: time_cls) -> bool:
    """Weekday monotonic session check; no holiday calendar is maintained."""
    if at.weekday() >= 5:
        return False
    wall = at.timetz().replace(tzinfo=None)
    afternoon_close = min(AFTERNOON_CLOSE, close)
    return ((MORNING_OPEN <= wall <= MORNING_CLOSE)
            or (AFTERNOON_OPEN <= wall <= afternoon_close))


DEFAULT_CALENDAR_GLOB = "calendar-*.json"
DEFAULT_CALENDAR_DIR = feed.CALENDAR_DIR


class MarketCalendar:
    """Exchange holidays from the bundled SH/SZ calendar files.

    `in_session` alone only knows weekends, so on a weekday holiday the loop
    kept fetching a frozen last-close snapshot, the kernel rolled T+1 forward
    and the book traded on stale prices. A day no file covers is `unknown` and
    is never traded: guessing "weekday means open" is exactly that failure.
    """

    def __init__(self, documents: Sequence[Mapping[str, Any]]):
        self.ranges: list[tuple[str, str]] = []
        self.holidays: list[tuple[str, str]] = []
        for document in documents:
            start, end = str(document["coverage_start"]), str(document["coverage_end"])
            if start > end:
                raise LoopError(f"calendar coverage {start}..{end} is inverted")
            self.ranges.append((start, end))
            for item in document.get("holidays") or []:
                self.holidays.append((str(item["start"]), str(item["end"])))

    @classmethod
    def load(cls, paths: Sequence[str | Path]) -> "MarketCalendar":
        documents = []
        for path in paths:
            try:
                documents.append(json.loads(Path(path).read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError) as error:
                raise LoopError(f"unreadable calendar {path}: {error}") from error
        if not documents:
            raise LoopError("no trading calendar found")
        return cls(documents)

    def day(self, at: datetime) -> str:
        key = at.date().isoformat()
        if not any(start <= key <= end for start, end in self.ranges):
            return "unknown"
        if at.weekday() >= 5:
            return "weekend"
        if any(start <= key <= end for start, end in self.holidays):
            return "holiday"
        return "trading"


def default_calendar_paths() -> list[Path]:
    return sorted(DEFAULT_CALENDAR_DIR.glob(DEFAULT_CALENDAR_GLOB))


def market_day(at: datetime, calendar: "MarketCalendar | None") -> str:
    """`trading`, `weekend`, `holiday` or `unknown`; weekday-only without a calendar."""
    if calendar is None:
        return "weekend" if at.weekday() >= 5 else "trading"
    return calendar.day(at)


def seconds_to_next_boundary(at: datetime, interval: int) -> float:
    """Sleep to the next absolute interval boundary, not a fixed interval.

    Never returns 0. Sitting exactly on a boundary would otherwise mean
    "do not sleep", so the loop would re-poll the same instant forever --
    burning CPU and, under a virtual clock, never advancing.
    """
    epoch = at.timestamp()
    remainder = math.fmod(epoch, interval)
    wait = interval - remainder if remainder > 0 else interval
    return float(wait)


# ---- JSON logging ---------------------------------------------------------

# ---- HTTP transport ------------------------------------------------------

def json_payload_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, allow_nan=False,
        separators=(",", ":")).encode("utf-8")


def http_json(url: str, payload: Mapping[str, Any] | None = None, *,
              timeout: float = 30.0,
              opener: Callable[..., Any] = urllib.request.urlopen) -> Any:
    """One JSON request/response. Caller handles HTTP failures explicitly."""
    data = None if payload is None else json_payload_bytes(payload)
    request = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data else "GET")
    try:
        with opener(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as error:
        # Keep the kernel's own explanation. It was thrown away once and a whole
        # session went by seeing only "HTTP Error 422" -- while the body said
        # exactly which field was rejected.
        detail = ""
        try:
            detail = error.read().decode("utf-8", "replace")[:400]
        except Exception:  # noqa: BLE001 - a missing body must not mask the status
            pass
        if detail:
            raise urllib.error.HTTPError(
                error.url, error.code,
                f"{error.reason}: {detail}", error.headers, None) from error
        raise
    return json.loads(body.decode("utf-8"))


class Kernel:
    def __init__(self, api: str, *, opener: Callable[..., Any] = urllib.request.urlopen,
                 timeout: float = 30.0):
        self.api = api.rstrip("/")
        self.opener = opener
        self.timeout = timeout

    def _url(self, path: str) -> str:
        return self.api + path

    def get(self, path: str, *, timeout: float | None = None) -> Any:
        return http_json(self._url(path), timeout=self.timeout if timeout is None else timeout,
                         opener=self.opener)

    def post(self, path: str, payload: Mapping[str, Any], *,
             timeout: float | None = None) -> Any:
        # The advice endpoint inherits the kernel's own blocking AI call, which
        # legitimately runs 45-60s; the 30s default is for cheap reads.
        return http_json(self._url(path), payload,
                         timeout=self.timeout if timeout is None else timeout,
                         opener=self.opener)


# ---- Round identity and response reporting -------------------------------

def round_identity(snapshot: Mapping[str, Any]) -> tuple[str, str]:
    """Use the capture clock for the round and the quote clock for its day."""
    text = snapshot.get("quote_time")
    parsed = feed.source_datetime(text)
    if parsed is None:
        raise LoopError(f"quote_time cannot name a trading day: {text!r}")
    local = parsed.astimezone(feed.SHANGHAI)
    fetched = feed.source_datetime(snapshot.get("fetched_at"))
    capture = fetched.astimezone(feed.SHANGHAI) if fetched is not None else local
    if capture.date() != local.date():
        capture = local
    day = local.date().isoformat()
    return f"{day}-{capture:%H%M%S}", day


MAX_QUOTE_AGE = timedelta(minutes=10)
"""How old a quote may be and still be priced or filled.

The Rust live-loop refuses a snapshot it cannot date inside the session day;
the Python scheduler used to accept a snapshot whose source time was missing
(flagged only in a log line) and then waited through a multi-second AI call
before posting it. A stale or estimated quote could therefore be scored, valued
and filled. Same rule here, applied again *after* the AI call, because that wait
is long enough for a fresh quote to become stale.
"""


class StaleQuote(LoopError):
    """The snapshot cannot be trusted as a live price for this round."""


def require_fresh_quote(snapshot: Mapping[str, Any], *,
                        now: datetime | None = None,
                        elapsed: timedelta | None = None) -> datetime:
    """Return the round's reference time, or raise if it may not trade.

    Three separate questions, and only the first two can be answered by the
    snapshot alone:

    * **When was this snapshot taken?** `fetched_at` is our own clock at fetch
      time; `quote_time` is the *source's* own observation time when the source
      supplies one. When no usable source time exists, the feed flags
      `quote_time_estimated`. That flag means "unverified provenance", not
      "stale": refusing every such round stalled the whole scheduler for a
      session, which is the opposite of fail-closed.
    * **How long have we held it?** `elapsed`, measured across the AI call.
    * **Is the market open?** A quote fetched outside the session cannot be
      traded regardless of provenance.

    So: refuse when provenance is unknown *and* the fetch clock is outside the
    session, or when we have held the snapshot too long. Pass a verified source
    time when one exists.
    """
    fetched = feed.source_datetime(snapshot.get("fetched_at"))
    observed = feed.source_datetime(snapshot.get("quote_time"))
    estimated = bool(snapshot.get("quote_time_estimated"))
    reference = (fetched or now or datetime.now(tz=timezone.utc)).astimezone(feed.SHANGHAI)
    if elapsed is not None and elapsed > MAX_QUOTE_AGE:
        raise StaleQuote(
            f"quote_stale: held for {elapsed.total_seconds():.0f}s before posting")
    if estimated or observed is None:
        # Provenance unknown: the snapshot is only usable if we took it inside
        # the session ourselves. Any other case is an untradeable guess.
        if not in_session(reference, time_cls(15, 0)):
            raise StaleQuote(
                "quote_not_self_dated: the source did not date its quote and it "
                f"was fetched outside the session ({reference.isoformat()})")
        return reference
    local = observed.astimezone(feed.SHANGHAI)
    if fetched is not None:
        age = fetched.astimezone(feed.SHANGHAI) - local
        if age > MAX_QUOTE_AGE:
            raise StaleQuote(
                f"quote_stale: observed {local.isoformat()} was already "
                f"{age.total_seconds():.0f}s old when fetched")
        if age < -MAX_QUOTE_AGE:
            raise StaleQuote(
                f"quote_from_the_future: observed {local.isoformat()} leads its own fetch")
    if now is not None:
        drift = now.astimezone(feed.SHANGHAI) - local
        if drift > MAX_QUOTE_AGE:
            raise StaleQuote(
                f"quote_stale: observed {local.isoformat()} is "
                f"{drift.total_seconds():.0f}s behind the scheduler")
    return local


def blocked_top3(decisions: Any) -> list[list[Any]]:
    reasons = Counter(
        item.get("blocked_reason")
        for item in decisions or []
        if isinstance(item, Mapping) and item.get("blocked_reason")
    )
    return [[reason, count] for reason, count in reasons.most_common(3)]


def round_log_fields(response: Any) -> dict[str, Any]:
    body = response if isinstance(response, Mapping) else {}
    decisions = body.get("decisions")
    decision_count = body.get("decision_count")
    response_top3 = body.get("blocked_top3")
    trades = body.get("trades")
    ai = body.get("ai") if isinstance(body.get("ai"), Mapping) else {}
    equity = body.get("equity") if isinstance(body.get("equity"), Mapping) else {}
    if isinstance(decision_count, int) and not isinstance(decision_count, bool):
        count = decision_count
    elif isinstance(decisions, list):
        count = len(decisions)
    else:
        count = None
    if isinstance(response_top3, list):
        top3 = response_top3
    elif isinstance(decisions, list):
        top3 = blocked_top3(decisions)
    else:
        top3 = []
    return {
        "decisions": count,
        "trades": len(trades) if isinstance(trades, list) else None,
        "equity": equity.get("equity_cents"),
        "ai": {"ok": ai.get("ok"), "error": ai.get("error")},
        "blocked_top3": top3,
    }


def equity_cents(value: Any) -> int | None:
    if isinstance(value, Mapping):
        candidate = value.get("equity_cents")
        return candidate if isinstance(candidate, int) and not isinstance(candidate, bool) else None
    return None


# ---- One round and the resident loop --------------------------------------

def advice_market_state(
    account: Any, quotes: Sequence[Any],
) -> tuple[dict[str, int | None], int | None]:
    """Use this round's prices, not just the last committed account mark."""
    positions = account.get("positions") if isinstance(account, Mapping) else None
    if not isinstance(positions, list):
        return {}, equity_cents(account)
    positions = [position for position in positions if isinstance(position, Mapping)
                 and isinstance(position.get("symbol"), str) and position["symbol"]]
    symbols = {position["symbol"] for position in positions}
    current_prices = {quote["symbol"]: quote["price_cents"] for quote in quotes
                      if isinstance(quote, Mapping) and isinstance(quote.get("symbol"), str)
                      and quote["symbol"] in symbols and quote.get("tradable") is not False
                      and type(quote.get("price_cents")) is int and quote["price_cents"] > 0}
    cash = account.get("cash_cents")
    marked_equity = cash if type(cash) is int else None
    holding_prices = {}
    for position in positions:
        symbol = position["symbol"]
        last_price = position.get("last_price_cents")
        price = current_prices.get(symbol)
        if price is None and type(last_price) is int and last_price > 0:
            price = last_price
        holding_prices[symbol] = price
        quantity = position.get("quantity")
        if marked_equity is not None:
            if price is None or type(quantity) is not int or quantity <= 0:
                marked_equity = None
            else:
                marked_equity += quantity * price
    return holding_prices, marked_equity if marked_equity is not None else equity_cents(account)


def moved_by_bps(now: int | None, baseline: int | None, bps: int) -> bool:
    return (now is not None and baseline is not None and baseline > 0
            and abs(now - baseline) * 10_000 >= bps * baseline)


@dataclass(frozen=True)
class CachedAdvice:
    advice: Mapping[str, Any]
    round_number: int
    holding_prices: dict[str, int | None]
    equity: int | None
    requested_at: datetime


class RoundState:
    """Transport bookkeeping for the day's observed rounds and equity."""

    def __init__(self):
        self.day: str | None = None
        self.round_ids: list[str] = []
        self.equities: list[int] = []
        self.start_equity: int | None = None
        self.last_equity: int | None = None
        self.last_round_trades = 0
        self.ai_cache: CachedAdvice | None = None
        self.full_ai_cache: CachedAdvice | None = None
        self.last_guardrail_day: str | None = None
        self.last_guardrail_advice: dict[str, Any] | None = None
        self.previous_volumes: dict[str, int] = {}
        self.pulse_deltas: dict[str, deque[int]] = {}
        self.pulse_slot: int | None = None
        self.evolved: set[str] = set()

    def start_day(self, day: str) -> None:
        if day != self.day:
            self.day = day
            self.round_ids = []
            self.equities = []
            self.start_equity = None
            self.last_equity = None
            self.last_round_trades = 0
            self.ai_cache = None
            self.full_ai_cache = None
            self.previous_volumes.clear()
            self.pulse_deltas.clear()
            self.pulse_slot = None

    def fresh_full_advice(self, now: datetime) -> CachedAdvice | None:
        full = self.full_ai_cache
        if (full is not None
                and timedelta(0) <= now - full.requested_at < FULL_ADVICE_MAX_AGE
                and len(self.round_ids) + 1 - full.round_number < FULL_ADVICE_MAX_ROUND_GAP):
            return full
        return None

    def ai_refresh_trigger(self, cadence: int, now: datetime,
                           holding_prices: dict[str, int | None],
                           equity: int | None) -> str | None:
        cached = self.ai_cache
        if cached is None:
            return "initial"
        if len(self.round_ids) + 1 - cached.round_number >= cadence:
            return "cadence"
        wall = time_cls(now.hour, now.minute)
        if MORNING_OPEN <= wall <= time_cls(9, 45) or time_cls(14, 40) <= wall <= AFTERNOON_CLOSE:
            return "session_window"
        if self.last_round_trades > 0:
            return "post_trade"
        if holding_prices.keys() != cached.holding_prices.keys():
            return "holdings_changed"
        if any(moved_by_bps(price, cached.holding_prices[symbol], 150)
               for symbol, price in holding_prices.items()):
            return "price_move"
        if moved_by_bps(equity, cached.equity, 80):
            return "equity_move"
        if self.fresh_full_advice(now) is None:
            return "cadence"
        return None

    def record(self, round_id: str, response: Any) -> None:
        if round_id not in self.round_ids:
            self.round_ids.append(round_id)
        trades = response.get("trades") if isinstance(response, Mapping) else None
        self.last_round_trades = len(trades) if isinstance(trades, list) else 0
        value = equity_cents(response.get("equity") if isinstance(response, Mapping) else None)
        if value is not None:
            self.equities.append(value)
            if self.start_equity is None:
                self.start_equity = value
            self.last_equity = value

    def summary(self) -> dict[str, Any]:
        profit = (None if self.last_equity is None or self.start_equity is None
                  else self.last_equity - self.start_equity)
        max_drawdown = 0
        peak = self.equities[0] if self.equities else 0
        for value in self.equities:
            peak = max(peak, value)
            if peak > 0:
                max_drawdown = max(max_drawdown, (peak - value) * 10_000 // peak)
        return {
            "round_count": len(self.round_ids),
            "round_ids": list(self.round_ids),
            "profit_cents": profit,
            "equity_cents": self.last_equity,
            "max_drawdown_bps": max_drawdown,
            "source": "posted_round_responses",
        }


def compute_pulse_volume_ratios(
    quotes: Sequence[Mapping[str, Any]], state: RoundState,
) -> tuple[list[Mapping[str, Any]], dict[str, int], dict[str, deque[int]]]:
    """Return enriched quotes and the next volume state without mutating inputs."""
    enriched = []
    next_volumes: dict[str, int] = {}
    next_deltas = state.pulse_deltas.copy()
    for quote in quotes:
        if not isinstance(quote, Mapping):
            enriched.append(quote)
            continue
        row = dict(quote)
        row.pop("pulse_volume_ratio_bps", None)
        symbol, volume = row.get("symbol"), row.get("volume")
        if isinstance(symbol, str) and symbol and type(volume) is int and volume >= 0:
            next_volumes[symbol] = volume
            previous = state.previous_volumes.get(symbol)
            if previous is not None and volume > previous:
                delta = volume - previous
                history = deque(state.pulse_deltas.get(symbol, ()), maxlen=PULSE_VOLUME_WINDOW)
                if len(history) >= 2:
                    # Compare with earlier positive intervals, excluding this delta.
                    ratio = round(delta * 10_000 * len(history) / sum(history))
                    row["pulse_volume_ratio_bps"] = max(0, min(MAX_FACTOR_BPS, ratio))
                history.append(delta)
                next_deltas[symbol] = history
        enriched.append(row)
    return enriched, next_volumes, next_deltas


ROUND_POST_ATTEMPTS = 2
ROUND_POST_RETRY_SECS = 2.0


def round_post_retryable(error: BaseException) -> bool:
    """Only transient transport/server failures are safe to repeat.

    The kernel keys a round by ``round_id`` and returns the stored outcome for
    a duplicate POST, so retrying cannot double-fill a trade. A 4xx is the
    request itself (schema or body size) and would fail identically.
    """
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (408, 425, 429) or error.code >= 500
    return isinstance(error, (urllib.error.URLError, TimeoutError,
                              ConnectionError, OSError))


def round_post_error_fields(error: BaseException) -> dict[str, Any]:
    """Stable failure labels without guessing from the exception's text."""
    status = error.code if isinstance(error, urllib.error.HTTPError) else None
    if status == 413:
        kind = "payload_too_large"
    elif status == 422:
        kind = "schema_rejected"
    elif status is not None and 400 <= status < 500:
        kind = "client_rejected"
    elif status is not None:
        kind = "server_error"
    else:
        kind = "transport_error"
    return {"http_status": status, "error_kind": kind}


def settings_direct_retryable(reason: str) -> bool:
    """Whether a kernel advice failure is worth repeating through the direct path.

    A timeout or a connection failure means the provider is still busy or
    unreachable; sending the same large prompt again only queues a second
    request and can bill the round twice. Content, parse, and HTTP-status
    failures are different: the kernel answered, so the direct path may work.
    """
    text = reason.casefold()
    return not any(marker in text for marker in
                   ("timeout", "deadline", "not_configured",
                    "ai_http_error: io:", "connection reset", "connection refused"))


def settings_transient_drop(reason: str) -> bool:
    """True when the upstream gateway dropped the socket mid-response.

    Unlike a timeout (provider still working) or connection refused (host down),
    a fast peer disconnect usually reflects a stale keep-alive or transient
    proxy reset and is worth one quick retry inside the same deadline.
    """
    text = reason.casefold()
    return any(marker in text for marker in (
        "peer disconnected", "unexpected eof", "broken pipe",
        "connection reset by peer"))


def _advice_blocked_symbols(advice: Mapping[str, Any]) -> list[str]:
    # Settings advice is flat; the direct fallback wraps the model's JSON.
    symbols = advice.get("blocked_symbols")
    raw = advice.get("raw_advice")
    if not symbols and isinstance(raw, Mapping):
        symbols = raw.get("blocked_symbols")
    return [s.strip() for s in symbols if isinstance(s, str) and s.strip()] \
        if isinstance(symbols, list) else []


def merge_fast_advice(full: Mapping[str, Any], fast: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only the fast track's new judgment, plus both tracks' blocks."""
    # Full blocks come first: the kernel applies its own list cap in order.
    symbols = _advice_blocked_symbols(full) + _advice_blocked_symbols(fast)
    return {**fast, "blocked_symbols": list(dict.fromkeys(symbols))}


def guardrail_fallback_advice(prior: Mapping[str, Any]) -> dict[str, Any]:
    """Strip actionable suggestions from prior same-day advice, keeping only
    defensive guardrails (blocked_symbols + tightened entry_delta/weight_tilt)
    so a transient AI failure cannot bypass AI blocks with unguarded buys."""
    def _int_or(val: Any, default: int) -> int:
        return val if type(val) is int else default

    out: dict[str, Any] = {
        "model": prior.get("model") if isinstance(prior.get("model"), str) else "cached_guardrail",
        "confidence": max(50, min(100, _int_or(prior.get("confidence"), 60))),
        "bias": min(0, _int_or(prior.get("bias"), 0)),
        "entry_delta": min(15, max(10, _int_or(prior.get("entry_delta"), 10))),
        "weight_tilt_bps": max(-1000, min(-300, _int_or(prior.get("weight_tilt_bps"), -300))),
        "blocked_symbols": _advice_blocked_symbols(prior),
        "suggestions": [],
        "reason": "AI refresh failed transiently; preserving prior blocked_symbols and tightened entry guardrail with no new suggestions.",
    }
    if isinstance(prior.get("mode"), str) and prior["mode"]:
        out["mode"] = prior["mode"]
    return out


def run_round(*, config: "Config", kernel: Kernel, log: Log,
              state: RoundState, snapshot: Mapping[str, Any] | None = None) -> bool:
    """Execute one scheduled round. Returns whether a round was POSTed."""
    round_started = time.monotonic()
    # Prep runs inside a 180-second round and took 33-45s of it on 2026-11-30,
    # so which stage owns that time decides whether a slow AI answer still
    # leaves room to post. One total was not enough to say: the stages are
    # independent (a quote pull, two ledger reads, three remote blocks), and a
    # single `prep_ms` could only ever show that something was slow.
    stage_ms: dict[str, int] = {}
    stage_mark = round_started

    def mark(stage: str) -> None:
        nonlocal stage_mark
        now = time.monotonic()
        stage_ms[stage] = max(0, round((now - stage_mark) * 1_000))
        stage_mark = now

    if snapshot is None:
        try:
            snapshot = config.feed_builder(
                config.universe, batch_size=config.batch,
                history_db=config.history_db)
        except feed.FeedError as error:
            log.emit("feed_failed", reason=str(error))
            return False
    mark("feed")
    quotes = snapshot.get("quotes")
    if not isinstance(quotes, list) or not quotes:
        log.emit("round_skipped", reason="empty_quote_snapshot",
                 quote_time=snapshot.get("quote_time"))
        return False
    try:
        observed_at = require_fresh_quote(snapshot)
        round_id, day = round_identity(snapshot)
    except LoopError as error:
        log.emit("round_skipped", reason=str(error),
                 quote_time=snapshot.get("quote_time"))
        return False
    state.start_day(day)
    # Cumulative volume across a skipped slot or the lunch break is not a
    # three-minute interval. Re-anchor the baseline without adding a delta.
    pulse_slot = (int(observed_at.timestamp()) // DEFAULT_INTERVAL
                  if config.interval == DEFAULT_INTERVAL else None)
    if state.pulse_slot is None or pulse_slot != state.pulse_slot + 1:
        state.previous_volumes.clear()
    quotes, state.previous_volumes, state.pulse_deltas = compute_pulse_volume_ratios(quotes, state)
    state.pulse_slot = pulse_slot
    snapshot = {**snapshot, "quotes": quotes}
    # The track record and resident facts are functions of the last settled
    # sessions, so they must be re-measured at the session boundary instead of
    # being frozen at process start.
    if state.day == day and not state.round_ids:
        refresh = getattr(config, "refresh_memory", None)
        if callable(refresh):
            refresh()
    held_since = time.monotonic()

    advice = None
    ai_started = None
    prep_ms = None
    ai_ms = 0
    ai_source = "disabled" if not config.ai_on else "none"
    ai_track = None
    ai_reused = False
    ai_trigger = None
    ai_checked_at = None
    ai_attempts = 0
    fallback_budget_ms = None
    fallback_budget_exhausted = False
    completion_tokens = None
    reasoning_tokens = None
    holding_prices, marked_equity = {}, None
    prev_cache: CachedAdvice | None = None
    fast_base: CachedAdvice | None = None
    if config.ai_on:
        account = None
        try:
            account = kernel.get("/v2/live/account")
        except Exception as error:  # noqa: BLE001 - digest state is optional
            log.emit("account_read_failed", reason=str(error))
            if _kernel_unreachable(error) and _kernel_is_down(kernel):
                # The round itself is posted to this kernel, so advice bought
                # now can never be applied: 24 such rounds cost 4M tokens.
                log.emit("round_skipped", round_id=round_id,
                         reason=f"kernel_unreachable: {type(error).__name__}")
                return False
        if config.ai_cadence > 1:
            holding_prices, marked_equity = advice_market_state(account, quotes)
            ai_checked_at = local_now(config.clock, feed.SHANGHAI)
            ai_trigger = state.ai_refresh_trigger(
                config.ai_cadence, ai_checked_at, holding_prices, marked_equity)
            if ai_trigger is None and state.ai_cache is not None:
                try:
                    settings = kernel.get("/v2/settings", timeout=2)
                except Exception:  # noqa: BLE001 - only an explicit disable invalidates the cache
                    settings = None
                if isinstance(settings, dict) and settings.get("ai_enabled") is False:
                    state.ai_cache = None
                    state.full_ai_cache = None
                    state.last_guardrail_advice = None
                    ai_source = "disabled"
                else:
                    advice = state.ai_cache.advice
                    ai_source, ai_reused = "cached", True
                    ai_track = "cached"
            else:
                if ai_trigger == "price_move":
                    fast_base = state.fresh_full_advice(ai_checked_at)
                if state.ai_cache is not None and state.day == day:
                    prev_cache = state.ai_cache
                # A failed refresh must not make pre-event advice usable again.
                state.ai_cache = None
            mark("cadence")
        else:
            ai_trigger = "cadence" if state.round_ids else "initial"

    if config.ai_on and not ai_reused and ai_source != "disabled":
        ai_track = "fast" if fast_base is not None else "full"
        trades = None
        try:
            trades = kernel.get("/v2/live/trades")
        except Exception as error:  # noqa: BLE001 - digest state is optional
            log.emit("trades_read_failed", reason=str(error))
        digest = market_digest(snapshot, account=account, trades=trades,
                               compact=ai_track == "fast")
        mark("digest")
        # The observer is otherwise stateless: it cannot see that its own blocks
        # in this regime gave up real gains. Load the measured record once per
        # session and hand it over, so advice is conditioned on its own results.
        # Which names deserve a news lookup: what we hold, plus what the ranking
        # surfaced. Searching the whole market would add latency for noise.
        held, candidates = news_watch_scope(digest)
        # Per-symbol lookups are the slow part, so only holdings get one; the
        # ranked names still match against the two market wires already in hand.
        blocks = fetch_optional_blocks([
            ("news", lambda: fetch_news_block(
                snapshot, held + candidates,
                per_symbol_watch=held[:NEWS_PER_SYMBOL_LIMIT])),
            ("heat", fetch_heat_block),
            ("northbound", fetch_northbound_block),
        ], log=log, round_id=round_id)
        mark("enrich")
        digest = attach_news(digest, blocks["news"])
        digest = attach_hot(digest, blocks["heat"])
        digest = attach_northbound(digest, blocks["northbound"])
        digest = attach_track_record(digest, config.track_record)
        if config.resident_memory:
            digest = attach_resident_memory(digest, config.resident_memory)
        settings_used = False
        settings_disabled = False
        direct_ok = False
        ai_started = time.monotonic()
        prep_ms = max(0, round((ai_started - round_started) * 1_000))
        stage_ms["attach"] = max(0, round((ai_started - stage_mark) * 1_000))
        ai_source = "settings"
        try:
            # `urllib`'s timeout bounds a single socket operation, not the
            # handshake: an unreachable provider leaves connect() in SYN-SENT
            # and the call hangs far past any per-op timer. Give the whole
            # request a wall-clock deadline so one dead endpoint cannot cost
            # the session its rounds.
            for settings_try in (1, 2):
                remaining_budget = max(0.0, AI_DEADLINE_SECS - (time.monotonic() - ai_started))
                answered, settings_resp, settings_error = _with_deadline_result(
                    # The kernel's advice call blocks on the provider for 45-60s on
                    # a reasoning answer, so the socket has to outlive that. With
                    # the 30s default every real answer was cut off and mislabelled
                    # as a deadline.
                    lambda rb=remaining_budget: kernel.post(
                        "/v2/settings/ai-advice", digest, timeout=rb + 5),
                    seconds=remaining_budget, label="ai")
                if answered and isinstance(settings_resp, dict) and (settings_resp.get("ok") or settings_resp.get("disabled")):
                    advice = settings_resp.get("advice")
                    settings_used = True
                    usage = settings_resp.get("usage") or {}
                    usage = usage if isinstance(usage, Mapping) else {}
                    reported = usage.get("attempts")
                    disabled = bool(settings_resp.get("disabled"))
                    settings_disabled = disabled
                    if disabled:
                        ai_attempts = 0
                    elif type(reported) is int and reported > 0:
                        ai_attempts = reported + (settings_try - 1)
                    else:
                        ai_attempts = settings_try
                    ai_source = "disabled" if disabled else "settings"
                    completion_tokens = usage.get("completion_tokens")
                    reasoning_tokens = usage.get("reasoning_tokens")
                    prompt_tokens = usage.get("prompt_tokens")
                    total_tokens = usage.get("total_tokens")
                    if (completion_tokens is None
                            and type(prompt_tokens) is int and type(total_tokens) is int):
                        completion_tokens = max(0, total_tokens - prompt_tokens)
                    # The kernel owns this call, so only it can report what the
                    # provider billed. Without this the round logged no usage at all
                    # and prompt-cache behaviour was invisible.
                    log.emit("ai_usage", round_id=round_id,
                             attempt=ai_attempts, attempts=ai_attempts,
                             ai_source=ai_source, model=config.llm_model,
                             status="disabled" if disabled else "completed",
                             prompt_tokens=usage.get("prompt_tokens"),
                             cached_prompt_tokens=usage.get("cached_prompt_tokens"),
                             total_tokens=usage.get("total_tokens"),
                             completion_tokens=completion_tokens,
                             reasoning_tokens=reasoning_tokens)
                    break
                if answered:
                    # The kernel answered and refused. Say why instead of leaving
                    # the round with a bare advice=false, then fall back as before.
                    reason = settings_resp.get("error") if isinstance(settings_resp, dict) else "no_response"
                    if (settings_try == 1
                            and settings_transient_drop(str(reason))
                            and (AI_DEADLINE_SECS - (time.monotonic() - ai_started)) >= 60.0):
                        log.emit("ai_settings_retry", round_id=round_id,
                                 reason=str(reason), attempt=settings_try)
                        continue
                    log.emit("ai_settings_failed", round_id=round_id, error=str(reason))
                    direct_ok = settings_direct_retryable(str(reason))
                    break
                if settings_error is not None:
                    # It answered with an HTTP error: still a response, so the
                    # endpoint is reachable but unusable.
                    log.emit("ai_settings_failed", round_id=round_id,
                             error=f"{type(settings_error).__name__}: {settings_error}")
                    direct_ok = settings_direct_retryable(
                        f"{type(settings_error).__name__}: {settings_error}")
                    break
                # Deadline hit. The kernel's own request may still be running,
                # so a second 166k-token call would bill the prompt twice.
                log.emit("ai_settings_failed", round_id=round_id,
                         error="settings_deadline_exceeded")
                break
        except Exception as error:  # noqa: BLE001 - report, then decide on fallback
            log.emit("ai_settings_failed", round_id=round_id,
                     error=f"{type(error).__name__}: {error}")
            direct_ok = settings_direct_retryable(f"{type(error).__name__}: {error}")
        if not settings_used and direct_ok:
            # Give the transport a timeout inside the deadline so it fails on
            # its own terms and logs a real reason, rather than being abandoned.
            # `AI_DEADLINE_SECS` bounds the AI phase as a whole, so a kernel
            # call that already burned 110s leaves the direct attempt only the
            # remainder instead of starting a fresh budget window.
            remaining = max(0.0, AI_DEADLINE_SECS - (time.monotonic() - ai_started))
            fallback_budget_ms = max(0, round(remaining * 1_000))
            ai_source = "direct"
            if remaining < MIN_DIRECT_FALLBACK_SECS:
                fallback_budget_exhausted = True
                log.emit("fallback_budget_exhausted", round_id=round_id,
                         ai_source="direct", stage="direct_attempt",
                         remaining_ms=fallback_budget_ms,
                         min_required_ms=round(MIN_DIRECT_FALLBACK_SECS * 1_000))
            else:
                direct = {}
                advice = _with_deadline(
                    lambda: raw_advice(
                        digest, base_url=config.llm_base,
                        api_key=config.llm_key, model=config.llm_model,
                        timeout=max(1.0, remaining - 2),
                        opener=config.opener, log=log, round_id=round_id,
                        budget_secs=remaining, telemetry=direct,
                        ai_source="direct"),
                    seconds=remaining, label="ai-direct")
                ai_attempts = direct.get("attempts", 0)
                completion_tokens = direct.get("completion_tokens")
                reasoning_tokens = direct.get("reasoning_tokens")
                fallback_budget_ms = direct.get("fallback_budget_ms",
                                                fallback_budget_ms)
                fallback_budget_exhausted = bool(
                    direct.get("fallback_budget_exhausted"))
        if fast_base is not None and isinstance(advice, Mapping):
            advice = merge_fast_advice(fast_base.advice, advice)
        if advice is None and not settings_disabled:
            # Keep the guardrail even after clearing the cadence cache so
            # repeated failures cannot bypass it or delay the next refresh.
            fallback_source = prev_cache.advice if prev_cache is not None else (
                state.last_guardrail_advice if state.last_guardrail_day == day else None)
            if fallback_source is not None:
                advice = guardrail_fallback_advice(fallback_source)
                ai_source = ai_track = "cached_guardrail"
                ai_reused = True
                log.emit("ai_guardrail_fallback", round_id=round_id,
                         ai_trigger=ai_trigger,
                         blocked_count=len(advice["blocked_symbols"]),
                         entry_delta=advice["entry_delta"])

    if config.ai_on and ai_started is not None:
        ai_ms = max(0, round((time.monotonic() - ai_started) * 1_000))
    ai_observation = {
        "prep_ms": prep_ms,
        # Which stage inside prep owned the time. Summing these reproduces
        # `prep_ms` (bar a millisecond of rounding), so a stage that regresses
        # is visible instead of being lost in one aggregate.
        "prep_stage_ms": stage_ms or None,
        "ai_ms": ai_ms,
        "ai_source": ai_source,
        "ai_track": ai_track,
        "ai_reused": ai_reused,
        "ai_trigger": ai_trigger,
        "attempts": ai_attempts,
        "fallback_budget_ms": fallback_budget_ms,
        "fallback_budget_exhausted": fallback_budget_exhausted,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
    }
    # The AI call can take long enough for the quote to age out; the freshness
    # rule has to hold at the moment of posting, not only at ingest.
    if config.ai_on:
        try:
            require_fresh_quote(
                snapshot, now=local_now(config.clock, feed.SHANGHAI),
                elapsed=timedelta(seconds=time.monotonic() - held_since))
        except StaleQuote as error:
            log.emit("round_skipped", round_id=round_id, reason=str(error),
                     quote_time=snapshot.get("quote_time"), **ai_observation)
            return False

    if prep_ms is None:
        ai_observation["prep_ms"] = max(
            0, round((time.monotonic() - round_started) * 1_000))
    payload = {
        "round_id": round_id,
        "quote_time": snapshot.get("quote_time"),
        "fetched_at": snapshot.get("fetched_at"),
        "quotes": quotes,
        "advice": advice,
        "note": "live_paper_loop transport" if not config.ai_on
                else "live_paper_loop transport with raw LLM advice",
    }
    post_attempts = 0
    response = None
    # `round_post_failed.attempts` counts HTTP attempts; keep the AI attempt
    # count out of the way so one event cannot carry two meanings for it.
    failure_observation = {
        key: value for key, value in ai_observation.items()
        if key != "attempts"
    }
    request_bytes = len(json_payload_bytes(payload))
    post_limit = ROUND_POST_ATTEMPTS
    while post_attempts < post_limit:
        post_attempts += 1
        try:
            response = kernel.post(ROUND_SUMMARY_PATH, payload)
            break
        except Exception as error:  # noqa: BLE001 - transport reports and continues
            reason = f"{type(error).__name__}: {error}"
            if (isinstance(error, urllib.error.HTTPError) and error.code == 422
                    and payload.get("advice") is not None):
                log.emit("round_post_advice_rejected", round_id=round_id,
                         http_status=422, reason=reason)
                payload["advice"] = advice = None
                ai_source, ai_reused = "rejected_422", False
                state.ai_cache = None
                ai_observation.update(ai_source=ai_source, ai_reused=ai_reused)
                failure_observation.update(ai_source=ai_source, ai_reused=ai_reused)
                request_bytes = len(json_payload_bytes(payload))
                # Give the advice-free payload exactly one attempt, even if the
                # transient retry budget was already used by the original payload.
                post_limit = post_attempts + 1
                continue
            if post_attempts < post_limit and round_post_retryable(error):
                log.emit("round_post_retry", round_id=round_id,
                         attempt=post_attempts, reason=reason,
                         delay_ms=round(ROUND_POST_RETRY_SECS * 1_000))
                time.sleep(ROUND_POST_RETRY_SECS)
                continue
            log.emit("round_post_failed", round_id=round_id,
                     reason=reason,
                     attempts=post_attempts,
                     request_bytes=request_bytes,
                     **round_post_error_fields(error),
                     **failure_observation)
            return False
    if response is None:
        log.emit("round_post_failed", round_id=round_id,
                 reason="round_post_no_response", attempts=post_attempts,
                 request_bytes=request_bytes, http_status=None,
                 error_kind="no_response",
                 **failure_observation)
        return False
    state.record(round_id, response)
    fields = round_log_fields(response)
    if fields["ai"]["ok"] is True and not ai_reused and isinstance(advice, Mapping):
        state.last_guardrail_day = day
        state.last_guardrail_advice = dict(advice)
    if ai_checked_at is not None:
        # Only the Rust kernel decides whether the raw advice was valid.
        if fields["ai"]["ok"] is not True:
            state.ai_cache = None
        elif not ai_reused and isinstance(advice, Mapping) and advice:
            row = response.get("round")
            if not isinstance(row, Mapping) or row.get("idempotent") is not True:
                cached = CachedAdvice(advice, len(state.round_ids), holding_prices,
                                      marked_equity, ai_checked_at)
                state.ai_cache = cached
                if ai_track == "full":
                    state.full_ai_cache = cached
    log.emit("round", round_id=round_id, quote_time=payload["quote_time"],
             quote_time_estimated=bool(snapshot.get("quote_time_estimated")),
             history_status=(snapshot.get("history") or {}).get("status"),
             sample_count=len(quotes), advice=advice is not None,
             post_attempts=post_attempts, request_bytes=request_bytes,
             **ai_observation,
             **fields)
    return True


def close_evolve(*, config: "Config", kernel: Kernel, log: Log,
                 state: RoundState, now: datetime) -> None:
    """POST an inert daily evolution proposal once; never send accept=true."""
    if state.day is None or state.day in state.evolved:
        return
    payload = {
        "day": state.day,
        "created_at": now.isoformat(),
        "summary": state.summary(),
        "accept": False,
    }
    try:
        response = kernel.post("/v2/live/evolve", payload)
    except Exception as error:  # noqa: BLE001 - log, do not activate anything
        log.emit("evolve_failed", day=state.day,
                 reason=f"{type(error).__name__}: {error}")
        return
    preview = response.get("preview") if isinstance(response, Mapping) else None
    log.emit("evolve", day=state.day, accepted=False,
             reason=preview.get("reason") if isinstance(preview, Mapping) else None,
             proposal=preview.get("proposal") if isinstance(preview, Mapping) else None,
             summary=payload["summary"])
    state.evolved.add(state.day)


class Config:
    def __init__(self, *, api: str, universe: str, history_db: str | None,
                 interval: int, close: time_cls, ai_on: bool, max_rounds: int,
                 once: bool, zone: ZoneInfo, llm_base: str, llm_key: str,
                 llm_model: str, batch: int = feed.DEFAULT_BATCH_SIZE,
                 log_path: str | Path | None = DEFAULT_LOG_PATH,
                 opener: Callable[..., Any] = urllib.request.urlopen,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 sleep: Callable[[float], None] = time.sleep,
                 feed_builder: Callable[..., Mapping[str, Any]] | None = None,
                 track_record: Mapping[str, Any] | None = None,
                 resident_memory: str | None = None,
                 ledger_db: str | None = None,
                 memory_root: str | None = None,
                 calendar: MarketCalendar | None = None,
                 ai_cadence: int = 1):
        self.calendar = calendar
        self.api, self.universe, self.history_db = api, universe, history_db
        self.interval, self.close = interval, close
        self.ai_on, self.max_rounds, self.once = ai_on, max_rounds, once
        self.ai_cadence = ai_cadence
        self.zone, self.llm_base = zone, llm_base
        self.llm_key, self.llm_model = llm_key, llm_model
        self.track_record = track_record
        self.resident_memory = resident_memory
        self.ledger_db, self.memory_root = ledger_db, memory_root
        self.batch, self.log_path = batch, log_path
        self.opener, self.clock, self.sleep = opener, clock, sleep
        self.feed_builder = feed_builder or feed.build_snapshot

    def refresh_memory(self) -> None:
        """Re-measure the observer's own record from the settled ledger.

        Loading it only in ``config_from_args`` froze the card at process start:
        a resident loop that stayed up for a week kept telling the model about
        the week before, and a loop started before the first session closed
        handed it an empty card for the rest of the day. The record is a
        function of the last settled sessions, so it belongs to the session
        boundary, not to the process.
        """
        card = load_track_record(self.ledger_db) if self.ledger_db else None
        if card is not None:
            self.track_record = card
        if self.memory_root:
            refreshed = refresh_resident_block(self.memory_root, None, card=card)
            if refreshed:
                self.resident_memory = refreshed


def next_session_open(after: datetime, zone: ZoneInfo,
                      calendar: MarketCalendar | None = None) -> datetime:
    """The next 09:30 in `zone` strictly after `after` on a trading day.

    Used to sleep across the close instead of exiting. Exiting would hand the
    process to systemd's Restart=always, which turns every closed-market minute
    into a fresh start-exit cycle and floods the journal with noise.

    Holidays are skipped. A day no calendar covers stops the walk there: the
    loop wakes on it, reports `calendar_coverage_missing` and does not trade,
    so a missing calendar surfaces the next morning instead of being guessed.
    """
    local = after.astimezone(zone)
    candidate = local.replace(hour=MORNING_OPEN.hour, minute=MORNING_OPEN.minute,
                              second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=1)
    while market_day(candidate, calendar) in ("weekend", "holiday"):
        candidate += timedelta(days=1)
    return candidate


def startup_slot_is_committed(kernel: Kernel, now: datetime, interval: int) -> bool:
    latest = kernel.get("/v2/live/rounds?limit=1", timeout=4)
    if not isinstance(latest, list):
        raise LoopError("invalid latest-round response")
    if not latest:
        return False
    row = latest[0]
    stamp = feed.source_datetime(row.get("started_at")) if isinstance(row, Mapping) else None
    if stamp is None:
        raise LoopError("latest round has no valid capture time")
    return stamp.timestamp() // interval == now.timestamp() // interval


def run_loop(config: Config, *, log: Log | None = None) -> int:
    """Resident scheduler. Returns an exit code; all clocks can be injected."""
    log = log or Log(config.log_path)
    kernel = Kernel(config.api, opener=config.opener)
    state = RoundState()
    rounds = 0
    waits = 0
    check_startup_slot = not config.once
    last_idle_reason: str | None = None
    try:
        while True:
            now = local_now(config.clock, config.zone)
            day_kind = market_day(now, config.calendar)
            if day_kind == "trading" and in_session(now, config.close):
                last_idle_reason = None
                waits = 0
                if check_startup_slot:
                    check_startup_slot = False
                    wait = seconds_to_next_boundary(now, config.interval)
                    try:
                        covered = startup_slot_is_committed(kernel, now, config.interval)
                    except (OSError, ValueError, LoopError) as error:
                        log.emit("startup_round_check_failed", reason=type(error).__name__)
                        wait_for_boundary = True
                    else:
                        # An off-slot startup round can overrun the next slot
                        # and leave a permanent gap in the day's watch report.
                        wait_for_boundary = covered or wait < STARTUP_MIN_ROUND_WINDOW_SECS
                        if covered:
                            state.start_day(now.date().isoformat())
                            log.emit("startup_slot_already_committed", local_time=now.isoformat())
                        elif wait_for_boundary:
                            log.emit("startup_waiting_for_boundary", local_time=now.isoformat(),
                                     seconds=round(wait, 3))
                    if wait_for_boundary:
                        next_tick = now.timestamp() + wait
                        clock = local_now(config.clock, config.zone).timestamp()
                        config.sleep(max(0, next_tick - clock))
                        continue
                if config.max_rounds is None or rounds < config.max_rounds:
                    posted = run_round(config=config, kernel=kernel, log=log, state=state)
                    if config.once:
                        return 0 if posted else 1
                    if posted:
                        rounds += 1
                    # A round may have crossed the next interval boundary.
                    # Schedule from completion rather than the start time.
                    now = local_now(config.clock, config.zone)
                else:
                    log.emit("round_limit_reached", rounds=rounds)
            elif day_kind != "trading":
                # Log once per state change, not once per poll: a weekend or a
                # lunch break would otherwise write an identical line forever.
                # `unknown` means no calendar covers today; it is reported as
                # its own reason so the watch can alert instead of idling.
                reason = {"weekend": "weekend", "holiday": "market_holiday",
                          "unknown": "calendar_coverage_missing"}[day_kind]
                if last_idle_reason != reason:
                    last_idle_reason = reason
                    log.emit("outside_session", reason=reason,
                             local_time=now.isoformat())
            else:
                if last_idle_reason != "not_in_session":
                    last_idle_reason = "not_in_session"
                    log.emit("outside_session", reason="not_in_session",
                             local_time=now.isoformat())
            if config.once:
                return 0
            past_close = (now.timetz().replace(tzinfo=None) >= config.close
                          or day_kind != "trading")
            if past_close:
                # Settle the day's record once, then wait for the next open
                # rather than exiting.
                if state.day is not None and state.day not in state.evolved:
                    close_evolve(config=config, kernel=kernel, log=log,
                                 state=state, now=now)
                if config.max_rounds is not None and rounds >= config.max_rounds:
                    return 0
                target = next_session_open(now, config.zone, config.calendar)
                delay = max(1.0, (target - now).total_seconds())
                waits += 1
                if waits > MAX_CONSECUTIVE_WAITS:
                    # The clock never reached the computed open. Give the
                    # process back to the supervisor rather than spinning.
                    log.emit("wait_limit_reached", waits=waits,
                             until=target.isoformat())
                    return 1
                log.emit("waiting_for_open", until=target.isoformat(),
                         seconds=round(delay))
                state.evolved.clear()  # a new trading day may evolve again
                config.sleep(delay)
                continue
            if config.max_rounds is not None and rounds >= config.max_rounds:
                return 0
            delay = seconds_to_next_boundary(now, config.interval)
            config.sleep(delay)
    except KeyboardInterrupt:
        log.emit("interrupted", rounds=rounds)
        return 130


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--universe", default=str(feed.DEFAULT_UNIVERSE))
    parser.add_argument("--memory-root",
                        help="directory holding the observer's resident memory")
    parser.add_argument("--ledger-db",
                        help="read-only intraday ledger used to measure the observer's "
                             "own track record; omitted means no track record is sent")
    parser.add_argument("--history-db",
                        default=os.environ.get("ASTOCK_HISTORY_DB"),
                        help="optional sqlite bar DB; missing means no history")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL)
    parser.add_argument("--close", default=DEFAULT_CLOSE)
    parser.add_argument("--ai", choices=("on", "off"), default="off")
    parser.add_argument("--ai-cadence", type=int, default=3,
                        help="refresh AI every N rounds or sooner on market/account events (default: 3)")
    parser.add_argument("--max-rounds", type=int, default=None)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--timezone", default=DEFAULT_TIMEZONE)
    parser.add_argument("--calendar", action="append", default=None,
                        help="SH/SZ trading calendar JSON; repeat for several years "
                             "(default: every data/calendar-*.json)")
    parser.add_argument("--log", default=str(DEFAULT_LOG_PATH))
    return parser


def refresh_resident_block(path: str | None, ledger_db: str | None,
                           card: Mapping[str, Any] | None = None) -> str | None:
    """Re-measure the resident block from the ledger, then read it back.

    A frozen block describes the days it was built on and slowly stops being
    true. Re-deriving at each session start keeps the facts on the newest
    settled sessions while learned rules survive in ``resident.json``.

    ``card`` lets the caller share a scorecard it already measured: walking a
    multi-gigabyte ledger twice for the same numbers costs the first round of
    the session about eight seconds.
    """
    if not path:
        return None
    try:
        from ai_memory import collect, scorecard
        from ai_resident import refresh, render_resident, read_resident
        from pathlib import Path as _Path
        import sqlite3

        if card is None and ledger_db:
            db = sqlite3.connect(_Path(ledger_db).resolve().as_uri() + "?mode=ro", uri=True)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            try:
                card = scorecard(collect(db))
            finally:
                db.close()
        if card is not None:
            refresh(_Path(path), card)
        return render_resident(read_resident(_Path(path))) or None
    except Exception:  # noqa: BLE001 - memory is an enhancement, not a precondition
        return load_resident_block(path)


AI_DEADLINE_SECS = 150.0
"""Wall-clock ceiling for one advice request.

This bound has to cover the kernel's *whole* attempt sequence, not one HTTP
call: the kernel tries twice (a direct-JSON request with reasoning off, then a
reasoning request with a larger cap) at `ai_timeout_secs` each. Measured on the
live model with a 21k-token digest, a reasoning answer takes 45-60s (8k-11k
reasoning tokens), so `ai_timeout_secs` is 110 and the first attempt fits inside
this ceiling. The second attempt is cut by the ceiling and the round fails
closed instead of stalling the scheduler. When the kernel itself times out, the
loop does not spend the remaining ~20s on a duplicate prompt; a direct fallback
only runs for content, parse, or HTTP-status failures.

The ceiling also exists for the failure mode the kernel cannot see: connect() to
a dead host sitting in SYN-SENT, where no per-socket timer fires and the round
would otherwise wait far longer than any budget.
"""

MIN_DIRECT_FALLBACK_SECS = 30.0
"""Shortest direct fallback worth starting.

Below this the outer AI deadline cannot fit a request plus the freshness and
posting work that follows. This also keeps a kernel timeout from spending the
last ~20 seconds on a duplicate prompt while the provider is still busy.
"""

NEWS_DEADLINE_SECS = 20.0
"""Hard ceiling for one additive enrichment call.

These fetches are enhancement only: a provider that stops answering must not
hold the round. The transport timeout alone was not enough — an unreachable
host leaves the socket in SYN-SENT, and several serial lookups stack up far
past the timer, which is exactly how 2026-11-24 lost five rounds. Enriched
blocks are therefore run on a worker thread with a wall-clock deadline and
abandoned when it passes.
"""

ENRICH_DEADLINE_SECS = 6.0
"""Ceiling for a single-endpoint enrichment (heat, northbound).

These are one request each and normally answer in well under a second, so a
dead endpoint is identified quickly instead of holding the round for the full
multi-lookup budget.
"""

ENRICHMENT_SKIP_ROUNDS = 5
"""How many rounds a failed optional block stays skipped.

Both 同花顺 endpoints (market heat, northbound flow) are unreachable from this
host: every round paid their deadline for a block that always came back empty,
which pushed a three-minute round past ninety seconds. A failure now parks the
block for five rounds (about fifteen minutes) — the round keeps its margin and
the block returns by itself when the source does. Counting rounds instead of
wall time keeps the check free of a clock the tests already control elsewhere.
"""

_enrichment_skip: dict[str, int] = {}
_enrichment_lock = threading.Lock()
_enrichment_inflight: set[str] = set()


def optional_block(name: str, work: Callable[[], Any]) -> Any:
    """Fetch an additive block, skipping it while its last attempt failed."""
    with _enrichment_lock:
        remaining = _enrichment_skip.get(name, 0)
        if remaining > 0:
            _enrichment_skip[name] = remaining - 1
            return None
        # A second caller for the same block joins no work in flight. The
        # scheduler is single-instance, but this prevents a race between the
        # three concurrent enrichment workers from doubling a provider call.
        if name in _enrichment_inflight:
            return None
        _enrichment_inflight.add(name)
    try:
        block = work()
    finally:
        with _enrichment_lock:
            _enrichment_inflight.discard(name)
    with _enrichment_lock:
        if block:
            _enrichment_skip.pop(name, None)
        else:
            _enrichment_skip[name] = ENRICHMENT_SKIP_ROUNDS
    return block


def fetch_optional_blocks(specs: Sequence[tuple[str, Callable[[], Any]]],
                          *, log: Log | None = None,
                          round_id: str | None = None) -> dict[str, Any]:
    """Fetch additive blocks concurrently without adding an outer thread pool.

    Each ``fetch_*_block`` keeps its own wall-clock deadline (news 20s, heat
    and northbound 6s) and turns timeouts/errors into ``None``. A dedicated
    daemon thread per block avoids nesting an extra ``ThreadPoolExecutor``
    around those existing deadline workers, so one hung provider cannot occupy
    a pool slot needed by another block. ``optional_block`` still owns the
    shared cooldown under a lock.
    """
    if not specs:
        return {}
    results: dict[str, Any] = {}
    finished: Queue[tuple[str, Any]] = Queue()

    def run(name: str, work: Callable[[], Any]) -> None:
        try:
            value = optional_block(name, work)
        except Exception:  # noqa: BLE001 - additive data is never a precondition
            with _enrichment_lock:
                _enrichment_skip[name] = ENRICHMENT_SKIP_ROUNDS
            value = None
        finished.put((name, value))

    threads = []
    for name, work in specs:
        thread = threading.Thread(target=run, args=(name, work),
                                  name=f"live-enrich-{name}", daemon=True)
        thread.start()
        threads.append(thread)

    # The block functions enforce their own tighter deadlines. This overall
    # wait is only a safety net for a bug in one of them.
    safety_seconds = max(NEWS_DEADLINE_SECS, ENRICH_DEADLINE_SECS) + 2.0
    deadline = time.monotonic() + safety_seconds
    while len(results) < len(specs):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            name, value = finished.get(timeout=remaining)
        except Empty:
            break
        results[name] = value
    for name, _work in specs:
        if name not in results:
            results[name] = None
            if log:
                log.emit("enrichment_deadline", round_id=round_id,
                         block=name, safety_ms=round(safety_seconds * 1_000))
    return {name: results[name] for name, _work in specs}


def _kernel_unreachable(error: BaseException) -> bool:
    """True when no HTTP response arrived at all (refused, DNS, timeout).

    An `HTTPError` is a real answer from the kernel, so it is never
    "unreachable"; it subclasses `URLError`, hence the order of the checks.
    """
    if isinstance(error, urllib.error.HTTPError):
        return False
    return isinstance(error, (urllib.error.URLError, OSError))


def _kernel_is_down(kernel: "Kernel") -> bool:
    """One cheap probe: is the kernel itself unreachable, or just one route?

    A single failed read is not proof -- `/account` can be broken while the
    round endpoint still accepts work -- so only an unreachable `/v2/health`
    stops the round.
    """
    try:
        kernel.get("/v2/health")
        return False
    except Exception as error:  # noqa: BLE001 - any answer at all means "up"
        return _kernel_unreachable(error)


def _with_deadline(work: Callable[[], Any], seconds: float = NEWS_DEADLINE_SECS,
                   label: str = "enrichment") -> Any:
    """Run ``work`` but give up after ``seconds``; never propagates its errors."""
    ok, value, _ = _with_deadline_result(work, seconds, label)
    return value if ok else None


def _with_deadline_result(work: Callable[[], Any],
                          seconds: float = NEWS_DEADLINE_SECS,
                          label: str = "enrichment") -> tuple[bool, Any, BaseException | None]:
    """Like ``_with_deadline`` but reports the failure instead of hiding it.

    The caller has to tell "the kernel answered and refused" (a decision) from
    "nothing came back before the deadline" (an outage). Only the second one
    used to trigger a duplicate 166k-token prompt through the direct path.
    Returns ``(answered, value, error)``; a timeout is ``(False, None, None)``.
    """
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(work)
        try:
            return True, future.result(timeout=seconds), None
        except FutureTimeout:
            # Python 3.11 made ``concurrent.futures.TimeoutError`` an alias of
            # the built-in ``TimeoutError``, so a worker that raised *its own*
            # socket timeout arrives here too. Treating that as our wall clock
            # hid every slow provider behind `settings_deadline_exceeded` and
            # skipped the direct fallback. Only a future that is still running
            # means the deadline really expired.
            if future.done():
                try:
                    return True, future.result(), None
                except BaseException as error:  # noqa: BLE001 - reported, not raised
                    return False, None, error
            return False, None, None
        except Exception as error:  # noqa: BLE001 - additive data is never a precondition
            return False, None, error
    finally:
        # Do not join: the abandoned call may still be waiting on a socket.
        pool.shutdown(wait=False, cancel_futures=True)


def fetch_northbound_block(seconds: float = ENRICH_DEADLINE_SECS) -> Mapping[str, Any] | None:
    """Northbound flows for this round, when the source can serve them."""
    def work() -> Mapping[str, Any] | None:
        from live_news import fetch_northbound
        from astock_public import PublicClient
        from source_http import SourceHttp
        return fetch_northbound(PublicClient(http=SourceHttp(timeout=6)))
    return _with_deadline(work, seconds, label="northbound")


def fetch_heat_block(seconds: float = ENRICH_DEADLINE_SECS) -> Mapping[str, Any] | None:
    """Market heat and concept tags, fetched once per round."""
    def work() -> Mapping[str, Any] | None:
        from live_news import fetch_hot_and_sectors
        from astock_public import PublicClient
        from source_http import SourceHttp
        return fetch_hot_and_sectors(PublicClient(http=SourceHttp(timeout=6)), limit=30)
    return _with_deadline(work, seconds, label="heat")


def news_watch_scope(digest: Mapping[str, Any], *,
                     candidate_limit: int = NEWS_CANDIDATE_LIMIT
                     ) -> tuple[list[str], list[str]]:
    """``(holdings, ranked candidates)`` — the names worth a news lookup.

    A name the model may be asked to buy deserves the same news coverage as a
    holding: blocking a fresh headline about a candidate because only positions
    were watched is how a round buys into a downgrade it never saw. The
    candidate list is capped because it only widens substring matching against
    the two market wires already in hand — it adds no requests, but an unbounded
    list would let a broad-market digest crowd out the held names.
    """
    held = [item.get("symbol") for item in (digest.get("held_positions") or [])
            if isinstance(item, Mapping) and item.get("symbol")]
    held = list(dict.fromkeys(held))
    ranked = [item.get("symbol") for item in (digest.get("ranked_candidates") or [])
              if isinstance(item, Mapping) and item.get("symbol")]
    candidates = [symbol for symbol in dict.fromkeys(ranked)
                  if symbol not in set(held)][:candidate_limit]
    return held, candidates


def fetch_news_block(snapshot: Mapping[str, Any], watch: Sequence[str], *,
                     per_symbol_watch: Sequence[str] | None = None
                     ) -> Mapping[str, Any] | None:
    """Symbol-linked headlines for this round, or nothing when the wires fail.

    News is additive: a provider outage must not stop a round, so a failure
    returns None and the observer simply reasons without headlines.
    ``per_symbol_watch`` keeps the slow per-symbol requests on the holdings.
    """
    def work() -> Mapping[str, Any] | None:
        from live_news import digest_news
        from astock_public import PublicClient
        from source_http import SourceHttp
        return digest_news(PublicClient(http=SourceHttp(timeout=6)), snapshot,
                           watch=watch, per_symbol_watch=per_symbol_watch)
    return _with_deadline(work, label="news")


def load_resident_block(path: str | None) -> str | None:
    """The resident memory block the observer reads every round.

    Regenerated from the committed ledger by ``ai_resident.refresh``; reading it
    here is a plain file read so a missing or corrupt block degrades to "no
    memory" rather than blocking the session.
    """
    if not path:
        return None
    try:
        from ai_resident import read_resident, render_resident
        block = render_resident(read_resident(Path(path)))
        return block or None
    except Exception:  # noqa: BLE001 - memory is an enhancement, not a precondition
        return None


def load_track_record(path: str | None) -> Mapping[str, Any] | None:
    """Measure the observer's own record from the ledger, or send nothing.

    A failure here must never block trading: an unreadable ledger simply means
    the model reasons without its history, exactly as it did before.
    """
    if not path:
        return None
    try:
        from ai_memory import scorecard, collect
        from pathlib import Path as _Path
        import sqlite3
        db = sqlite3.connect(_Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        try:
            return scorecard(collect(db))
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - memory is an enhancement, not a precondition
        return None


def config_from_args(args: argparse.Namespace) -> Config:
    if args.interval <= 0:
        raise LoopError("--interval must be positive")
    if args.ai_cadence < 1:
        raise LoopError("--ai-cadence must be at least 1")
    if args.max_rounds is not None and args.max_rounds <= 0:
        raise LoopError("--max-rounds must be positive")
    card = load_track_record(args.ledger_db)
    return Config(
        api=args.api, universe=args.universe, history_db=args.history_db,
        interval=args.interval, close=parse_clock(args.close),
        ai_on=args.ai == "on", ai_cadence=args.ai_cadence,
        max_rounds=args.max_rounds, once=args.once,
        zone=load_zone(args.timezone),
        llm_base=os.environ.get("ASTOCK_LLM_BASE", feed.DEFAULT_LLM_BASE),
        llm_key=os.environ.get("ASTOCK_LLM_KEY", ""),
        llm_model=os.environ.get("ASTOCK_LLM_MODEL", feed.DEFAULT_LLM_MODEL),
        log_path=args.log,
        track_record=card,
        resident_memory=refresh_resident_block(args.memory_root, None, card=card),
        # Without these two, `Config.refresh_memory` had nothing to re-read and
        # the card stayed frozen at process start for as long as the loop ran.
        ledger_db=args.ledger_db,
        memory_root=args.memory_root,
        calendar=MarketCalendar.load(args.calendar or default_calendar_paths()),
    )


def main(argv: Sequence[str] | None = None) -> int:
    try:
        config = config_from_args(build_parser().parse_args(argv))
        return run_loop(config)
    except LoopError as error:
        print(f"live_paper_loop: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - CLI must report, not traceback-only
        print(f"live_paper_loop: unexpected {type(error).__name__}: {error}",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
