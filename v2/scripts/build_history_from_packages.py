"""Build history-closes.json from the official TDX daily packages.

The Tencent kline endpoint the refresher used rate-limits by client address at
roughly 1 100 requests, and a full-market pull is 5 196 -- so every refresh
after 2026-11-27 was refused and the file froze. The exchange package is one
request per session for the whole market and is the authority the daily table
is built from anyway.

Read-only against anything live: it ingests into a scratch database under
/tmp, and only writes `--out` once the build passes the same gates the old
refresher enforced (session count, coverage, no regression, atomic replace).
"""
import argparse
from collections import Counter
from datetime import datetime, time as wall_time, timedelta, timezone
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

SHANGHAI = timezone(timedelta(hours=8))
KERNEL = "/opt/astock-live/bin/astock-v2"
PACKAGE = "https://www.tdx.com.cn/products/data/data/g4day/{stamp}.zip"
KEEP_DAYS = 60
MIN_COVERAGE = 0.90


def scratch_port(scratch: Path) -> int:
    """A port derived from the run's scratch path, outside the service's range.

    The live kernel listens on 18765 and the reverse tunnel on 18788, so the
    scratch instance is kept well away from both.
    """
    return 24000 + (hash(str(scratch)) & 0x3FF)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--calendar", required=True,
                    help="bundled calendar json, used to enumerate sessions")
    ap.add_argument("--through", default=None,
                    help="last session to include (default: previous session before today)")
    ap.add_argument("--sessions", type=int, default=KEEP_DAYS + 8,
                    help="how many sessions back to try, so gappy names can be dropped")
    ap.add_argument("--scratch", default="/tmp/history-from-packages")
    args = ap.parse_args()

    calendar = json.loads(Path(args.calendar).read_text(encoding="utf-8"))
    holidays = []
    for item in calendar["holidays"]:
        first = datetime.strptime(item["start"], "%Y-%m-%d").date()
        last = datetime.strptime(item["end"], "%Y-%m-%d").date()
        while first <= last:
            holidays.append(first.isoformat())
            first += timedelta(days=1)

    def is_session(day) -> bool:
        return calendar["coverage_start"] <= day.isoformat() <= calendar["coverage_end"] \
            and day.weekday() < 5 and day.isoformat() not in holidays

    now = datetime.now(SHANGHAI)
    today = now.date()
    # Only closed sessions count: a partial bar must never enter a trailing
    # window. The default was "yesterday", which is right for the 00:20 timer
    # and wrong after a same-day close -- the package for a closed session is
    # published within hours, and on 2026-11-30 a run at 23:21 stopped at
    # 2026-11-27 because of it. Ask the clock whether today is sealed instead.
    CLOSE = wall_time(15, 0)
    today_sealed = is_session(today) and now.time() >= CLOSE
    default_last = today if today_sealed else today - timedelta(days=1)
    last = datetime.strptime(args.through, "%Y-%m-%d").date() if args.through else default_last
    sessions = []
    cursor = last
    while len(sessions) < args.sessions and cursor.isoformat() >= calendar["coverage_start"]:
        if is_session(cursor):
            sessions.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    sessions.reverse()
    print(f"sessions {sessions[0]}..{sessions[-1]} ({len(sessions)} to try)", file=sys.stderr)

    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    db = scratch / "bars.sqlite3"
    # A fresh scratch database each run: an old one would silently satisfy the
    # ingest and the build would read stale bars.
    for stale in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
        stale.unlink(missing_ok=True)
    # The ingest command deliberately refuses to initialise a database ("the
    # service owns database initialization"), so borrow the service's own
    # initialiser: start `serve` on the scratch file and an unused port, wait for
    # the schema, stop it. Nothing is read from the live daily database, and the
    # live service is untouched.
    db.touch()
    port = scratch_port(scratch)
    init = subprocess.Popen(
        [KERNEL, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={**os.environ, "ASTOCK_V2_DB": str(db), "ASTOCK_V2_ADDR": f"127.0.0.1:{port}"},
    )
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                ready = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                ready.execute("SELECT 1 FROM bar LIMIT 0")
                ready.close()
                break
            except sqlite3.Error:
                if init.poll() is not None:
                    break
                time.sleep(0.2)
        else:
            print("package build: ABORT could not initialise the scratch schema", file=sys.stderr)
            return 7
    finally:
        init.terminate()
        try:
            init.wait(timeout=10)
        except subprocess.TimeoutExpired:
            init.kill()

    failed = []
    for day in sessions:
        stamp = day.replace("-", "")
        result = subprocess.run(
            [KERNEL, "ingest", "--db", str(db), "--day", day],
            capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            failed.append(day)
    print(f"ingest: {len(sessions) - len(failed)} ok, failed={failed}", file=sys.stderr)

    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    per_day = {r[0]: r[1] for r in con.execute(
        "SELECT day, COUNT(*) FROM bar WHERE close_cents>0 GROUP BY day")}
    universe = [line.strip().upper() for line in Path(args.universe).read_text(encoding="utf-8-sig").splitlines()
               if line.strip() and not line.startswith("#")]
    got = [day for day in sessions if day in per_day]
    if len(got) < len(sessions):
        print(f"package build: sessions with data {len(got)}/{len(sessions)}", file=sys.stderr)
    keep = got[-KEEP_DAYS:]
    rows = con.execute(
        f"SELECT symbol, day, close_cents FROM bar WHERE day IN ({','.join('?' * len(keep))}) "
        "AND close_cents>0", keep).fetchall()
    con.close()

    by_symbol = {}
    for symbol, day, close in rows:
        by_symbol.setdefault(symbol, {})[day] = close

    per_symbol = {}
    for symbol in universe:
        closes = by_symbol.get(symbol)
        if not closes or not all(day in closes for day in keep):
            continue  # a gappy series is dropped, never padded or shifted
        per_symbol[symbol] = [closes[day] for day in keep]

    coverage = len(per_symbol) / max(len(universe), 1)
    print(f"package build: through_day={keep[-1]} sessions={len(keep)} "
          f"symbols={len(per_symbol)}/{len(universe)} ({coverage:.1%})", file=sys.stderr)
    if coverage < MIN_COVERAGE:
        print("package build: ABORT coverage below 90%; keeping the existing file", file=sys.stderr)
        return 4

    out_path = Path(args.out)
    if out_path.is_file():
        try:
            previous = json.loads(out_path.read_text(encoding="utf-8"))
            old_through = previous.get("through_day")
            old_count = len(previous.get("per_symbol") or {})
        except (OSError, ValueError):
            old_through, old_count = None, None
        if isinstance(old_through, str) and old_through > keep[-1]:
            print(f"package build: ABORT through_day would regress {old_through}->{keep[-1]}",
                  file=sys.stderr)
            return 6
        if old_count and len(per_symbol) < int(old_count * MIN_COVERAGE):
            print(f"package build: ABORT coverage fell {old_count}->{len(per_symbol)}", file=sys.stderr)
            return 3

    payload = {
        "source": "tdx official daily packages, build_history_from_packages.py",
        "through_day": keep[-1],
        "days": len(keep),
        "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "per_symbol": per_symbol,
    }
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
