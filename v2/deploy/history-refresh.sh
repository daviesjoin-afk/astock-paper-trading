#!/bin/bash
# Keep history-closes.json covering every closed session.
#
# Two sources, tried in order of authority:
#
#   1. The exchange's official daily package: one request per session for the
#      whole market. This is the same package the daily table is built from.
#   2. Tencent's kline endpoint: one request per symbol. Its WAF refuses a
#      client address after roughly 1,100 requests, and a full-market pull is
#      5,196, so this source can only ever serve a partial refresh. It is a
#      fallback, rate-limited, not the primary.
#
# Nothing is downloaded when the file already covers the previous session: the
# `--skip-current-calendar` check runs first and costs zero requests.
set -u
cd /opt/astock-live || exit 1

UNIVERSE=live-a-universe.txt
OUT=history-closes.json
CALENDAR=data/calendar-2026-v1.json
PY=/usr/bin/python3
status=0

note() { printf 'history-refresh: %s\n' "$*"; }

already_current() {
    # Prints the covered session and returns 0 when the file is complete.
    $PY - "$OUT" "$CALENDAR" "$UNIVERSE" <<'PY'
import json, sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

out_path, calendar_path, universe_path = sys.argv[1:4]
KEEP_DAYS, STRICT_DAYS = 60, 20
try:
    calendar = json.loads(Path(calendar_path).read_text(encoding="utf-8"))
    today = datetime.now(timezone(timedelta(hours=8))).date()
    start = date.fromisoformat(calendar["coverage_start"])
    end = date.fromisoformat(calendar["coverage_end"])
    if not start <= today <= end:
        sys.exit(1)  # outside the calendar: do not guess, fall through to a fetch
    holidays = set()
    for item in calendar["holidays"]:
        first = date.fromisoformat(item["start"])
        last = date.fromisoformat(item["end"])
        while first <= last:
            holidays.add(first)
            first += timedelta(days=1)
    previous = today - timedelta(days=1)
    while previous >= start and (previous.weekday() >= 5 or previous in holidays):
        previous -= timedelta(days=1)
    if previous < start:
        sys.exit(1)
    payload = json.loads(Path(out_path).read_text(encoding="utf-8"))
    if payload["through_day"] != previous.isoformat() or payload["days"] != KEEP_DAYS:
        sys.exit(1)
    entries = payload["per_symbol"]
    if not isinstance(entries, dict):
        sys.exit(1)
except (OSError, KeyError, TypeError, ValueError):
    sys.exit(1)

symbols = [line.strip().upper() for line in Path(universe_path).read_text(encoding="utf-8-sig").splitlines()
           if line.strip() and not line.startswith("#")]
covered = sum(1 for symbol in symbols if isinstance(entries.get(symbol), list)
              and STRICT_DAYS <= len(entries[symbol]) <= KEEP_DAYS
              and all(type(close) is int and close > 0 for close in entries[symbol][-STRICT_DAYS:]))
if symbols and covered * 10 >= len(symbols) * 9:
    print(previous.isoformat())
    sys.exit(0)
sys.exit(1)
PY
}

if session=$(already_current); then
    note "already_current through_day=$session; no requests made"
    exit 0
fi
note "history is behind; rebuilding from the official packages"

# The package build writes only after its own coverage and no-regression gates,
# and replaces the file atomically, so a failed build keeps the previous one.
if $PY scripts/build_history_from_packages.py \
        --universe "$UNIVERSE" --out "$OUT" --calendar "$CALENDAR" \
        --scratch /opt/astock-live/work/history-build; then
    note "package build ok through_day=$($PY -c "import json;print(json.load(open('$OUT'))['through_day'])")"
    exit 0
else
    status=$?
    note "package build failed (exit $status); falling back to the kline endpoint"
fi

# Fallback. It refuses to run on its own when the address hit the WAF today,
# and paces its requests, so the most it can do is a slow partial attempt that
# keeps the existing file if it comes back short.
$PY scripts/refresh_history.py --universe "$UNIVERSE" --out "$OUT" --workers 2
fallback=$?
if [ "$fallback" -eq 0 ]; then
    note "kline fallback rebuilt the file"
    exit 0
fi
note "kline fallback also failed (exit $fallback); keeping the existing file"
exit "$fallback"
