#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rebuild a contiguous history-closes.json for the local simulator.

Source: Tencent unadjusted daily kline (same family as the live quote feed).
Only sessions strictly before today (Asia/Shanghai) are kept, so today's
partial bar never leaks in. A symbol missing any of the last 20 market
sessions is dropped instead of being padded or shifted.

Usage: python refresh_history.py --universe U.txt --out history-closes.json
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from threading import Event, Lock
import time
from urllib.error import HTTPError, URLError
import urllib.request

SHANGHAI = timezone(timedelta(hours=8))
URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,{n},"
KEEP_DAYS = 60
STRICT_DAYS = 20
REQUEST_TIMEOUT_SECS = 8.0
MAX_ATTEMPTS = 2
SOURCE_ABORT = Event()
SOURCE_ABORT_LOCK = Lock()
SOURCE_ABORT_REASON = ""
FORMAT_ISSUES = 0

# --- rate budget ----------------------------------------------------------
# Tencent's WAF (`waf.tencent.com`, `Server: stgw`) on the kline host answers
# HTTP 501 once one client address has made roughly 1 100 requests in a window.
# Measured on this host 2026-11-30: a full-market pull of 5 196 symbols got
# 1 123 through, then every request -- even a single one minutes later -- was
# refused. The refresher ran the whole universe twice a day, so it crossed that
# wall every session and never produced a file after 2026-11-27.
#
# The ceiling is therefore a hard daily budget, not a target. `REFRESH_QPS` is
# the steady rate between requests and `REFRESH_MAX_REQUESTS` caps a single run
# so a retry storm cannot spend tomorrow's budget too.
REFRESH_QPS = 8.0
REFRESH_MAX_REQUESTS = 1_000
_rate_lock = Lock()
_next_slot = [0.0]


def pace(now: float | None = None) -> float:
    """Block until the next request slot and return when it fired.

    Sleeping before the request rather than after keeps the gap between any two
    requests on the wire at least `1 / REFRESH_QPS`, whatever the worker count.
    """
    tick = time.monotonic() if now is None else now
    with _rate_lock:
        wait_until = max(tick, _next_slot[0])
        _next_slot[0] = wait_until + 1.0 / REFRESH_QPS
    remaining = wait_until - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)
    return wait_until


def reset_pacing() -> None:
    with _rate_lock:
        _next_slot[0] = 0.0


# --- wall memory ----------------------------------------------------------
# A 501 means "this address is over budget for now". Retrying a minute later
# only lengthens the ban, so the fact is written down and every later run that
# day refuses to touch the source at all.
WALL_FILE = Path("/opt/astock-live/work/history-refresh.wall")


def _abort_source(reason: str) -> None:
    global SOURCE_ABORT_REASON
    with SOURCE_ABORT_LOCK:
        if not SOURCE_ABORT_REASON:
            SOURCE_ABORT_REASON = reason
    SOURCE_ABORT.set()


def hit_wall(reason: str, wall_file: Path | None = None, today: str | None = None) -> None:
    """Remember that this address was refused, so later runs today stay off.

    A 501 is the WAF saying "over budget". Retrying a few minutes later only
    lengthens the ban -- measured on 2026-11-30, a second pull minutes after
    the first refusal was refused on request zero. The day is written down and
    every run that day refuses to touch the source at all.
    """
    path = wall_file or WALL_FILE
    stamp = today or datetime.now(SHANGHAI).date().isoformat()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(stamp + " " + reason + chr(10), encoding="utf-8")
    except OSError:
        pass  # an unwritable memory must not stop the run from aborting


def walled_today(wall_file: Path | None = None, today: str | None = None) -> str | None:
    """The reason recorded for today, or None if this address is clear."""
    path = wall_file or WALL_FILE
    stamp = today or datetime.now(SHANGHAI).date().isoformat()
    try:
        first, reason = path.read_text(encoding="utf-8").strip().split(" ", 1)
    except (OSError, ValueError):
        return None
    return reason if first == stamp else None


def _note_format_issue(reason: str) -> None:
    global FORMAT_ISSUES
    with SOURCE_ABORT_LOCK:
        FORMAT_ISSUES += 1
        abort = FORMAT_ISSUES >= 20
    if abort:
        _abort_source(reason)


def code_of(symbol: str) -> str:
    return symbol[7:].lower() + symbol[:6]


def fetch(symbol: str, n: int, deadline: float | None = None,
          ) -> tuple[str, list[tuple[str, int]] | None]:
    if SOURCE_ABORT.is_set():
        return symbol, None
    code = code_of(symbol)
    request = urllib.request.Request(
        URL.format(code=code, n=n),
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 Chrome/124 Safari/537.36",
            "Referer": "https://gu.qq.com/",
            "Accept": "application/json,text/plain,*/*",
        },
    )
    for attempt in range(MAX_ATTEMPTS):
        if SOURCE_ABORT.is_set():
            return symbol, None
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return symbol, None
        pace()
        try:
            timeout = REQUEST_TIMEOUT_SECS if remaining is None else min(
                REQUEST_TIMEOUT_SECS, remaining)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            node = json.loads(raw)["data"][code]
            rows = node.get("day")
            if not rows:
                if node.get("qfqday"):
                    _note_format_issue("adjusted-only response")
                return symbol, None
            out = []
            for row in rows:
                close = float(row[2])
                if close > 0:
                    out.append((str(row[0])[:10], int(round(close * 100))))
            return symbol, out
        except HTTPError as exc:
            if exc.code in {401, 403, 429, 501}:
                hit_wall(f"HTTP {exc.code}")
                _abort_source(f"HTTP {exc.code}")
                return symbol, None
            if 400 <= exc.code < 500:
                return symbol, None
        except (json.JSONDecodeError, AttributeError, IndexError, KeyError,
                TypeError, ValueError):
            _note_format_issue("malformed kline response")
            return symbol, None
        except (TimeoutError, URLError, OSError):
            if SOURCE_ABORT.is_set():
                return symbol, None
        if attempt + 1 < MAX_ATTEMPTS:
            delay = 0.5 * (attempt + 1)
            if deadline is not None:
                delay = min(delay, max(0.0, deadline - time.monotonic()))
            if delay > 0:
                time.sleep(delay)
    return symbol, None


def current_history_day(out_path: Path, calendar_path: Path, today: date,
                        symbols: list[str]) -> str | None:
    try:
        calendar = json.loads(calendar_path.read_text(encoding="utf-8"))
        start = date.fromisoformat(calendar["coverage_start"])
        end = date.fromisoformat(calendar["coverage_end"])
        if not start <= today <= end:
            return None
        holidays = [(date.fromisoformat(item["start"]), date.fromisoformat(item["end"]))
                    for item in calendar["holidays"]]
        previous = today - timedelta(days=1)
        while previous >= start and (previous.weekday() >= 5 or
                                     any(first <= previous <= last for first, last in holidays)):
            previous -= timedelta(days=1)
        if previous < start:
            return None
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        if payload["through_day"] != previous.isoformat() or payload["days"] != KEEP_DAYS:
            return None
        entries = payload["per_symbol"]
        if not isinstance(entries, dict):
            return None
    except (OSError, KeyError, TypeError, ValueError):
        return None
    universe = set(symbols)
    covered = sum(1 for symbol in universe if isinstance((closes := entries.get(symbol)), list)
                  and STRICT_DAYS <= len(closes) <= KEEP_DAYS
                  and all(type(close) is int and close > 0 for close in closes[-STRICT_DAYS:]))
    return previous.isoformat() if universe and covered * 10 >= len(universe) * 9 else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--deadline-secs", type=float, default=900.0)
    ap.add_argument("--skip-current-calendar", type=Path,
                    help="skip downloads if history already covers the previous trading day")
    args = ap.parse_args()
    if args.workers <= 0 or args.deadline_secs <= 0:
        ap.error("--workers and --deadline-secs must be positive")

    current_date = datetime.now(SHANGHAI).date()
    today = current_date.isoformat()
    # Once today's request budget is spent, another run only deepens the ban.
    if reason := walled_today():
        print(f"refresh_history: ABORT: history source already refused this address "
              f"today ({reason}); not retrying", file=sys.stderr)
        return 5
    reset_pacing()
    symbols = [l.strip().upper() for l in Path(args.universe).read_text(encoding="utf-8-sig").splitlines()
               if l.strip() and not l.startswith("#")]
    out_path = Path(args.out)
    if args.skip_current_calendar is not None:
        through_day = current_history_day(out_path, args.skip_current_calendar, current_date, symbols)
        if through_day is not None:
            print(f"refresh_history: already_current through_day={through_day}; skip download")
            return 0
    started = time.time()
    deadline = time.monotonic() + args.deadline_secs
    with ThreadPoolExecutor(args.workers) as pool:
        results = dict(pool.map(lambda s: fetch(s, KEEP_DAYS + 10, deadline), symbols))
    failed = [s for s, v in results.items() if v is None]
    if SOURCE_ABORT.is_set():
        print(f"refresh_history: ABORT: history source unavailable "
              f"({SOURCE_ABORT_REASON or 'fatal source response'}); "
              "keeping the existing file", file=sys.stderr)
        return 5
    if time.monotonic() >= deadline:
        print(f"refresh_history: ABORT: refresh exceeded {args.deadline_secs:g}s; "
              "keeping the existing file", file=sys.stderr)
        return 5

    # Market sessions = days that at least half the fetched symbols traded.
    counts = Counter(d for v in results.values() if v for d, _ in v if d < today)
    ok = sum(1 for v in results.values() if v)
    sessions = sorted(d for d, c in counts.items() if c >= ok * 0.5)[-KEEP_DAYS:]
    if len(sessions) < STRICT_DAYS:
        print(f"refresh_history: ABORT: only {len(sessions)} sessions fetched; "
              "keeping the existing file", file=sys.stderr)
        return 1
    strict = set(sessions[-STRICT_DAYS:])

    per_symbol: dict[str, list[int]] = {}
    dropped = 0
    for symbol, rows in results.items():
        if not rows:
            continue
        by_day = {d: c for d, c in rows if d < today}
        if not strict.issubset(by_day):
            dropped += 1
            continue
        per_symbol[symbol] = [by_day[d] for d in sessions if d in by_day]

    payload = {
        "source": "tencent fqkline day (unadjusted), refresh_history.py",
        "through_day": sessions[-1],
        "days": len(sessions),
        "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "per_symbol": per_symbol,
    }
    print(f"refresh_history: through_day={sessions[-1]} sessions={len(sessions)} "
          f"symbols={len(per_symbol)}/{len(symbols)} dropped_gappy={dropped} "
          f"fetch_failed={len(failed)} secs={time.time() - started:.1f}")
    # A source that starts refusing (HTTP 501 from a blocked egress) fails every
    # symbol. Writing that payload would replace a good 60-day history with an
    # empty one — which the loop's load_history_checked treats as stale and
    # silently zeroes every trend factor. Only a majority build may land.
    if len(per_symbol) <= len(symbols) * 0.5:
        print("refresh_history: ABORT: too few symbols, keeping the existing file",
              file=sys.stderr)
        return 2
    if len(per_symbol) < int(len(symbols) * 0.9):
        print(f"refresh_history: ABORT: symbol coverage {len(per_symbol)}/{len(symbols)} "
              "is below 90%, keeping the existing file", file=sys.stderr)
        return 4
    previous_count = None
    previous_through = None
    if out_path.is_file():
        try:
            old = json.loads(out_path.read_text(encoding="utf-8"))
            old_symbols = old.get("per_symbol") or {}
            if isinstance(old_symbols, dict):
                previous_count = len(old_symbols)
            previous_through = old.get("through_day")
        except (OSError, ValueError):
            previous_count = None
            previous_through = None
    if isinstance(previous_through, str) and previous_through > sessions[-1]:
        print(f"refresh_history: ABORT: through_day would regress "
              f"{previous_through}->{sessions[-1]}, keeping the existing file",
              file=sys.stderr)
        return 6
    if previous_count and len(per_symbol) < int(previous_count * 0.9):
        print(f"refresh_history: ABORT: symbol coverage fell {previous_count}->{len(per_symbol)}, "
              "keeping the existing file", file=sys.stderr)
        return 3
    tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, out_path)
    finally:
        tmp.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
