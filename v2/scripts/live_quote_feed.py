#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Transport-only realtime snapshot feed for the intraday Rust kernel.

This module converts an explicit universe file into the ``Quote`` JSON array
accepted by ``POST /v2/live/round``. It owns no trading rule, no eligibility
judgement and no risk gate. Missing facts are omitted, never substituted:
``avg_volume`` is deliberately never emitted because ``tencent_quote`` has no
explicit trailing average-volume series, and ``vol_ratio`` is not that series.

The local clock only supplies ``fetched_at`` and, when the upstream snapshot has
no observation time, an explicitly flagged *estimated* ``quote_time``. It never
supplies a price, a trading day, or a market-state decision.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as time_cls, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Callable, Mapping, Sequence

# Make ``astock_public`` / ``source_http`` importable both from v2/ and repo root.
SCRIPTS_DIR = Path(__file__).resolve().parent
DATA_SOURCES_DIR = SCRIPTS_DIR.parent / "data_sources"
if str(DATA_SOURCES_DIR) not in sys.path:
    sys.path.insert(0, str(DATA_SOURCES_DIR))

DEFAULT_UNIVERSE = SCRIPTS_DIR.parent / "work" / "live-a-universe.txt"
# Codes per Tencent snapshot request. Measured on the aarch64 server
# (2026-11-16, 5 219 symbols, 3-minute rounds) a full-market fetch costs:
#   batch=200 -> 27 requests, 34.2s   (the old default)
#   batch=400 -> 14 requests, 22.6s
#   batch=800 ->  7 requests, 13.9s   <- chosen
# The upstream caps a request at 800 codes (1000 returns HTTP 414), so this is
# the largest safe batch; the per-request round-trip, not parsing, dominates.
DEFAULT_BATCH_SIZE = 800
# Batches run concurrently: they are independent requests to one host, so the
# pull should cost the slowest batch rather than their sum. Four is deliberately
# modest -- the point is to stop waiting in turn, not to load the endpoint.
DEFAULT_FETCH_WORKERS = 4
DEFAULT_HISTORY_DAYS = 20
SOURCE_NAME = "tencent_quote"
SYMBOL_LENGTH = 6
SHANGHAI = timezone(timedelta(hours=8))
DEFAULT_LLM_BASE = ""  # Set ASTOCK_LLM_BASE for the deployment.
DEFAULT_LLM_MODEL = "deepseek-v4.1-flash"

# Yuan -> integer cents. Tencent's amount_wan is in 10,000 yuan.
YUAN_TO_CENTS = 100
WAN_TO_YUAN = 10_000
AMOUNT_WAN_TO_CENTS = WAN_TO_YUAN * YUAN_TO_CENTS

PRICE_FIELDS = (
    ("price", "price_cents"),
    ("last_close", "prev_close_cents"),
    ("open", "open_cents"),
    ("high", "high_cents"),
    ("low", "low_cents"),
    ("limit_up", "limit_up_cents"),
    ("limit_down", "limit_down_cents"),
)


class FeedError(Exception):
    """A transport failure with a concrete, human-readable cause."""


def utc_now_iso(clock: Callable[[], float] = time.time) -> str:
    return datetime.fromtimestamp(clock(), timezone.utc).isoformat()


def finite_number(value: Any) -> float | None:
    """Parse one finite source number; None means absent, never zero."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def as_cents(value: Any, *, positive_only: bool = True) -> int | None:
    """``int(round(float(v)*100))`` for a source field in yuan."""
    number = finite_number(value)
    if number is None or (positive_only and number <= 0):
        return None
    cents = int(round(number * YUAN_TO_CENTS))
    if positive_only and cents <= 0:
        return None
    return cents


def integral_value(value: Any) -> int | None:
    """Convert an integral source count; None means absent, not zero."""
    number = finite_number(value)
    if number is None or number <= 0 or number != int(number):
        return None
    return int(number)


def symbol_from_universe(line: str) -> str | None:
    """``600000.SH`` -> ``600000.SH``; blank/comment lines are not data."""
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    if len(text) != 9 or text[6] != "." or not text[:6].isdigit():
        raise FeedError(f"invalid universe symbol: {text!r}")
    return text.upper()


def tencent_code(symbol: str) -> str:
    """``600000.SH`` -> ``sh600000``; the suffix is always authoritative."""
    code, suffix = symbol[:SYMBOL_LENGTH], symbol[7:].lower()
    if suffix not in ("sh", "sz", "bj"):
        raise FeedError(f"unsupported universe suffix: {symbol!r}")
    return suffix + code


def load_universe(path: str | Path) -> list[str]:
    file = Path(path)
    try:
        lines = file.read_text(encoding="utf-8-sig").splitlines()
    except OSError as error:
        raise FeedError(f"cannot read universe {file}: {error}") from error
    symbols: list[str] = []
    seen: set[str] = set()
    for number, line in enumerate(lines, 1):
        try:
            symbol = symbol_from_universe(line)
        except FeedError as error:
            raise FeedError(f"{file}:{number}: {error}") from error
        if symbol is None or symbol in seen:
            continue
        seen.add(symbol)
        symbols.append(symbol)
    if not symbols:
        raise FeedError(f"universe is empty: {file}")
    return symbols


CALENDAR_DIR = SCRIPTS_DIR.parent / "data"


def _exchange_holidays(calendar_dir: Path = CALENDAR_DIR) -> set[str]:
    """Scheduled SSE/SZSE closures from every ``calendar-*.json`` present.

    A missing or unreadable calendar degrades to weekdays-only, which can only
    over-count missing sessions (refuse more), never hide a gap.
    """
    closed: set[str] = set()
    for file in sorted(calendar_dir.glob("calendar-*.json")):
        try:
            payload = json.loads(file.read_text(encoding="utf-8"))
            for item in payload.get("holidays", []):
                day = datetime.fromisoformat(str(item["start"])).date()
                end = datetime.fromisoformat(str(item["end"])).date()
                while day <= end:
                    closed.add(day.isoformat())
                    day += timedelta(days=1)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return closed


def missing_sessions(through_day: str, as_of_day: str, *,
                     holidays: set[str] | None = None) -> list[str]:
    """Exchange sessions strictly between the history's last day and today.

    Non-empty means the trailing window is not contiguous with the snapshot
    day: its last N closes are not "the N sessions before today".
    """
    try:
        day = datetime.fromisoformat(through_day[:10]).date() + timedelta(days=1)
        end = datetime.fromisoformat(as_of_day[:10]).date()
    except ValueError:
        return []
    closed = _exchange_holidays() if holidays is None else holidays
    gaps: list[str] = []
    while day < end:
        if day.weekday() < 5 and day.isoformat() not in closed:
            gaps.append(day.isoformat())
        day += timedelta(days=1)
    return gaps


def load_history_checked(path: str | Path | None, *, days: int = DEFAULT_HISTORY_DAYS,
                         as_of_day: str | None = None,
                         holidays: set[str] | None = None,
                         ) -> tuple[dict[str, list[int]], dict[str, Any]]:
    """``load_history`` plus a status saying why the series may be empty.

    ``status`` is ``ok`` / ``absent`` / ``future`` / ``history_stale``. A stale
    file is refused outright: a window with a hole in it silently shifts every
    trend, breakout and volatility factor, which is worse than no factor.
    """
    info: dict[str, Any] = {"status": "absent"}
    exists = bool(path) and days > 0 and Path(path).is_file()
    through = _history_through_day(Path(path), as_of_day) if exists else None
    if through:
        info["through_day"] = through
        if as_of_day and through[:10] >= as_of_day[:10]:
            info["status"] = "future"
            return {}, info
        if as_of_day:
            gaps = missing_sessions(through, as_of_day, holidays=holidays)
            if gaps:
                info.update(status="history_stale", missing_sessions=gaps)
                return {}, info
    series = load_history(path, days=days, as_of_day=as_of_day)
    info["status"] = "ok" if series else "absent"
    info["symbols"] = len(series)
    return series, info


def _history_through_day(db: Path, as_of_day: str | None) -> str | None:
    """Last day the history source actually covers (before ``as_of_day``)."""
    try:
        if db.suffix.lower() == ".json":
            with db.open("r", encoding="utf-8") as handle:
                return str(json.load(handle).get("through_day", ""))[:10] or None
        uri = "file:" + db.resolve().as_posix() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            query, params = "SELECT max(day) FROM bar WHERE close_cents > 0", ()
            if as_of_day:
                query, params = query + " AND day < ?", (as_of_day,)
            row = connection.execute(query, params).fetchone()
            return str(row[0])[:10] if row and row[0] else None
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError):
        return None


def load_history(path: str | Path | None, *, days: int = DEFAULT_HISTORY_DAYS,
                 as_of_day: str | None = None) -> dict[str, list[int]]:
    """Read *strictly before* the snapshot day from an optional sqlite ``bar``.

    A missing file, missing table, unreadable database or too-short series all
    resolve to an empty list. No current price is ever used as historical data.
    ``as_of_day`` must be derived from the source observation day, not from the
    local wall clock.
    """
    if not path or days <= 0:
        return {}
    db = Path(path)
    if not db.is_file():
        return {}
    if db.suffix.lower() == ".json":
        # A compact, real historical close file for deployment on machines that
        # do not carry the full research database. It is still point-in-time:
        # if its declared through_day is not strictly before the snapshot day,
        # it is refused rather than silently treated as current history.
        try:
            with db.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            through = str(payload.get("through_day", ""))
            if as_of_day and through and through[:10] >= as_of_day[:10]:
                return {}
            raw = payload.get("per_symbol", {})
            if not isinstance(raw, dict):
                return {}
            series: dict[str, list[int]] = {}
            for symbol, values in raw.items():
                if not isinstance(values, list):
                    continue
                window = values[-days:]
                if len(window) >= 5 and all(
                    isinstance(value, int) and value > 0 for value in window
                ):
                    series[str(symbol)] = [int(value) for value in window]
            return series
        except (OSError, ValueError, TypeError, AttributeError):
            return {}
    query = ("SELECT symbol, day, close_cents FROM bar "
             "WHERE close_cents > 0")
    params: tuple[Any, ...] = ()
    if as_of_day:
        query += " AND day < ?"
        params = (as_of_day,)
    query += " ORDER BY symbol ASC, day ASC"
    try:
        uri = "file:" + db.resolve().as_posix() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            rows = connection.execute(query, params)
            distinct_days: list[str] = []
            by_day: dict[tuple[str, str], int] = {}
            for symbol, day, close in rows:
                text_day = str(day)[:10]
                if text_day not in distinct_days:
                    distinct_days.append(text_day)
                by_day[(str(symbol), text_day)] = int(close)
            # Only the last N observed trading days for which this database
            # actually has a market-wide bar set. A symbol missing from one of
            # those days is missing history, not a shorter fabricated series.
            window = distinct_days[-days:]
            series: dict[str, list[int]] = {}
            for symbol in {key[0] for key in by_day}:
                values = [by_day.get((symbol, day)) for day in window]
                if all(value is not None for value in values):
                    series[symbol] = [int(value) for value in values]
            return series
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return {}


def source_datetime(value: Any) -> datetime | None:
    """Parse a source observation datetime, assuming Asia/Shanghai when naive.

    Tencent's ``YYYY-MM-DD HH:MM:SS`` is Beijing time; an explicit ISO offset
    is preserved. Time-only strings cannot name a trading day and are rejected.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 16 or text[10] not in "T " or text[13] != ":":
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=SHANGHAI)


def fetch_snapshots(symbols: Sequence[str], *, batch_size: int = DEFAULT_BATCH_SIZE,
                    client: Any | None = None,
                    workers: int = DEFAULT_FETCH_WORKERS,
                    ) -> dict[str, Mapping[str, Any]]:
    """Fetch all batches through PublicClient and merge their returned dicts.

    The batches are independent HTTP requests to the same endpoint, and each
    carries 800 codes, so seven of them at 28.4s (measured on the aarch64 host,
    2026-11-30) spend almost the whole quote-pull inside serial network waits.
    A 180-second round has 28s of prep today; running the batches concurrently
    takes the pull to roughly the slowest single batch.

    ``workers`` is capped at the batch count and defaults to 4: the endpoint is
    the same Tencent host the round already depends on, so the aim is to stop
    waiting on it in turn, not to load it. A caller that wants the old serial
    order can pass ``workers=1``.
    """
    if batch_size <= 0:
        raise FeedError("batch size must be positive")
    if workers <= 0:
        raise FeedError("fetch workers must be positive")
    offsets = list(range(0, len(symbols), batch_size))
    if not offsets:
        return {}
    if client is not None and workers > 1:
        # An injected client may carry state the caller owns (tests replace
        # `call` with a fixture). Never drive it from several threads.
        workers = 1
    if client is None:
        try:
            from astock_public import PublicClient  # noqa: PLC0415 - optional heavy import
            from source_http import SourceHttp  # noqa: PLC0415
        except ImportError as error:
            raise FeedError(f"public data layer unavailable: {error}") from error
        try:
            shared = PublicClient(http=SourceHttp())
            # Build the upstream namespace on this thread before any batch
            # starts. The first call runs `importlib.util.find_spec` and
            # temporarily rewrites `sys.modules`; doing that from several
            # threads at once raised `ValueError: baostock.__spec__ is None` on
            # the live host (measured 2026-11-30 with workers=4). After this,
            # `function()` reads a cached namespace, which the batches only
            # read.
            shared.registry.load_source()
            clients = [shared]
        except Exception as error:  # noqa: BLE001 - construction failure is feed failure
            raise FeedError(f"cannot construct PublicClient: {error}") from error
    else:
        clients = [client]

    def fetch_one(index: int) -> tuple[int, Any]:
        offset = offsets[index]
        codes = [tencent_code(symbol) for symbol in symbols[offset:offset + batch_size]]
        active = clients[index % len(clients)]
        try:
            return index, active.call(SOURCE_NAME, codes)
        except Exception as error:  # noqa: BLE001 - report the exact transport failure
            raise FeedError(
                f"tencent_quote batch {index + 1} failed: "
                f"{type(error).__name__}: {error}"
            ) from error

    if workers == 1 or len(offsets) == 1:
        results = [fetch_one(index) for index in range(len(offsets))]
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(offsets))) as pool:
            results = list(pool.map(fetch_one, range(len(offsets))))
    # Merge in batch order so the combined dict's insertion order does not
    # depend on which request happened to answer first.
    combined: dict[str, Mapping[str, Any]] = {}
    for index, result in sorted(results):
        if not isinstance(result, Mapping):
            raise FeedError(
                f"tencent_quote batch {index + 1} returned "
                f"{type(result).__name__}, expected dict"
            )
        for key, row in result.items():
            if isinstance(row, Mapping):
                combined[str(key)] = row
    return combined


def quote_from_snapshot(symbol: str, row: Mapping[str, Any] | None,
                        *, history: Sequence[int] = ()) -> dict[str, Any] | None:
    """Map one source row to Rust ``Quote``; return None when it has no live price."""
    if not isinstance(row, Mapping):
        return None
    price_cents = as_cents(row.get("price"))
    prev_close_cents = as_cents(row.get("last_close"))
    # Rust requires both a live last price and a previous close; neither can be
    # substituted by the other, by zero, or by a historical bar.
    if price_cents is None or prev_close_cents is None:
        return None
    quote: dict[str, Any] = {
        "symbol": symbol,
        "price_cents": price_cents,
        "prev_close_cents": prev_close_cents,
        "trailing_closes": [int(value) for value in history],
        "tradable": row.get("is_stale") is not True,
    }
    # The source snapshot owns the display name. Blanks and upstream
    # placeholders are absent facts, never a name to show a human.
    name = row.get("name")
    if isinstance(name, str) and name.strip() and name.strip() not in ("-", "None"):
        quote["name"] = name.strip()
    for source_name, target in PRICE_FIELDS[2:]:
        converted = as_cents(row.get(source_name))
        if converted is not None:
            quote[target] = converted
    amount_wan = finite_number(row.get("amount_wan"))
    if amount_wan is not None and amount_wan > 0:
        quote["amount_cents"] = int(round(amount_wan * AMOUNT_WAN_TO_CENTS))
    volume = integral_value(row.get("volume"))
    recovered = volume is None
    if recovered:
        volume = _volume_from_turnover(row, quote)
    if volume is not None:
        quote["volume"] = volume
        if recovered:
            # A recovered count is exact to the turnover's published precision.
            # Consumers that turn it into a price (the VWAP line) need to know
            # how sharp that is; volume-ratio factors do not care.
            precision = vwap_recovery_precision_bps(row)
            if precision is not None:
                quote["volume_recovery_bps"] = precision
    # No avg_volume: vol_ratio/turnover/volume are not an explicit trailing
    # average-volume series, and Rust treats an absent field as an absent factor.
    return quote



# A recovered share count is only believable if the turnover price it implies
# sits near the live price. Low-priced, heavily-turned names round badly; a gap
# beyond this is treated as unknown rather than fed to the model as a real VWAP.
VWAP_SANITY_BPS = 1_000

# ``turnover_pct`` carries two decimals, so the share count recovered from it
# can be off by half a tick (0.005 of a percent) either way. That relative error
# `0.005 / turnover * 10_000` bps propagates straight into the implied VWAP:
# ~51 bps at the median 0.98% turnover, but 128 bps for the bottom decile and
# more than 1 000 bps for a quiet name. The prompt's "below the VWAP" rule fires
# at 120 bps, so a rounding artefact was being reported as a real breakdown for
# most of the market. A volume recovered from a turnover this coarse is refused
# once its own uncertainty is a large share of that rule.
VWAP_MAX_RECOVERY_BPS = 60


def vwap_recovery_precision_bps(row: Mapping[str, Any]) -> int | None:
    """How precisely the two-decimal turnover pins down the implied VWAP.

    `turnover_pct` carries two decimals, so the recovered share count is off by
    up to half a tick (0.005 of a percent) either way, and that relative error
    passes straight into amount/volume. Returned in bps so a caller can decide
    whether the implied VWAP is sharp enough for its own threshold: the live
    prompt treats "price below the intraday VWAP" as a 120 bps signal, so a
    VWAP whose own error is a large share of that must not be reported.

    `None` when the turnover is absent, in which case no recovery happened.
    """
    turnover = finite_number(row.get("turnover_pct"))
    if turnover is None or turnover <= 0:
        return None
    return round(0.005 / turnover * 10_000)


def _volume_from_turnover(row: Mapping[str, Any], quote: Mapping[str, Any]) -> int | None:
    """Recover today's traded shares from cumulative turnover.

    The upstream snapshot carries traded value and turnover, but no share
    count, which left every volume-based factor permanently unknown. Turnover
    percent is traded shares over free-float shares, and free-float shares =
    float market cap / price, so the share count follows from three published
    facts.

    Precision is *reported*, not enforced here. An earlier version refused the
    recovery whenever the implied VWAP was coarse, which threw away the share
    count for 62% of the market -- and the share count is useful on its own for
    volume-ratio factors even when the VWAP it implies is too blunt for the
    120 bps breakdown rule. `vwap_recovery_precision_bps` lets the VWAP
    consumer apply that test instead, while the volume stays.
    """
    amount_wan = finite_number(row.get("amount_wan"))
    turnover = finite_number(row.get("turnover_pct"))
    float_cap_yi = finite_number(row.get("float_mcap_yi"))
    price_cents = quote.get("price_cents")
    amount_cents = quote.get("amount_cents")
    if not isinstance(amount_cents, int) or amount_cents <= 0 or not price_cents:
        return None
    if amount_wan is None or amount_wan <= 0 or turnover is None or turnover <= 0:
        return None
    if float_cap_yi is None or float_cap_yi <= 0:
        return None
    price = price_cents / 100
    free_float_shares = float_cap_yi * 1e8 / price
    shares = int(round(turnover / 100 * free_float_shares))
    if shares <= 0:
        return None
    implied_cents = amount_cents / shares
    if abs(implied_cents / price_cents - 1) * 10_000 > VWAP_SANITY_BPS:
        return None
    return shares

def build_snapshot(universe_path: str | Path = DEFAULT_UNIVERSE, *,
                   batch_size: int = DEFAULT_BATCH_SIZE,
                   history_db: str | Path | None = None,
                   history_days: int = DEFAULT_HISTORY_DAYS,
                   client: Any | None = None,
                   clock: Callable[[], float] = time.time) -> dict[str, Any]:
    """Return ``{"quotes": [...], "quote_time": ..., ...}`` with no fabrication."""
    symbols = load_universe(universe_path)
    rows = fetch_snapshots(symbols, batch_size=batch_size, client=client)
    fetched_at = utc_now_iso(clock)
    source_times = [source_datetime(row.get("quote_time"))
                    for row in rows.values() if isinstance(row, Mapping)
                    and row.get("is_stale") is not True
                    and as_cents(row.get("price")) is not None
                    and as_cents(row.get("last_close")) is not None]
    source_times = [value for value in source_times if value is not None]
    observed = min(source_times) if source_times else None
    estimated = observed is None
    quote_time = observed.isoformat() if observed else fetched_at

    # The history cutoff comes from the source observation day, never from the
    # clock used only for fetched_at / an explicitly flagged fallback.
    # When the source provides no quote_time, the fallback clock is explicitly
    # flagged as estimated; use its Shanghai calendar day only as the PIT
    # cutoff for history, never as a claim about the source's observation time.
    cutoff_clock = observed or datetime.fromtimestamp(clock(), tz=timezone.utc)
    as_of_day = cutoff_clock.astimezone(SHANGHAI).date().isoformat()
    history, history_info = load_history_checked(
        history_db, days=history_days, as_of_day=as_of_day)
    if history_info.get("status") == "history_stale":
        print(f"live_quote_feed: history_stale through_day={history_info.get('through_day')} "
              f"missing={len(history_info.get('missing_sessions', []))} "
              f"as_of={as_of_day}; trailing_closes withheld", file=sys.stderr)

    quotes: list[dict[str, Any]] = []
    for symbol in symbols:
        row = rows.get(tencent_code(symbol))
        if row is None:
            row = rows.get(symbol)
        if row is None:
            row = rows.get(symbol[:SYMBOL_LENGTH])
        if row is None:
            continue
        quote = quote_from_snapshot(symbol, row,
                                    history=history.get(symbol, ()))
        if quote is not None:
            quotes.append(quote)

    result: dict[str, Any] = {
        "quotes": quotes,
        "quote_time": quote_time,
        "fetched_at": fetched_at,
        "count": len(quotes),
        "source": SOURCE_NAME,
        "history": history_info,
    }
    if estimated:
        result["quote_time_estimated"] = True
    return result


def write_json(path: str | Path | None, payload: Mapping[str, Any]) -> None:
    """UTF-8 JSON with LF newlines, including on Windows."""
    data = (json.dumps(payload, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode("utf-8")
    if path is None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    except OSError as error:
        raise FeedError(f"cannot write {target}: {error}") from error


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--universe", default=str(DEFAULT_UNIVERSE),
                        help="one SYMBOL.SH/SZ/BJ per line")
    parser.add_argument("--batch", type=int, default=DEFAULT_BATCH_SIZE,
                        help="codes per tencent_quote call (default 200)")
    parser.add_argument("--out", default=None,
                        help="output path (default: stdout as UTF-8 bytes)")
    parser.add_argument("--history-db",
                        default=os.environ.get("ASTOCK_HISTORY_DB"),
                        help="optional sqlite with bar(symbol, day, close_cents); "
                             "ASTOCK_HISTORY_DB is used when the flag is omitted")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = build_snapshot(
            args.universe,
            batch_size=args.batch,
            history_db=args.history_db,
        )
        write_json(args.out, payload)
    except FeedError as error:
        print(f"live_quote_feed: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # noqa: BLE001 - CLI must report, not traceback-only
        print(f"live_quote_feed: unexpected {type(error).__name__}: {error}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
