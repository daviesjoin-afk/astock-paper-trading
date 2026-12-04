"""One health probe over the live paper book.

Checks the things that have actually gone wrong here: a stale round, a stalled
loop, an unreachable kernel or tunnel, a broken ledger, a degraded daily table,
and an equity jump that no trade explains.
"""
import json
import os
import sqlite3
import subprocess
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

SH = timezone(timedelta(hours=8))


def is_session_stale_check_active(now: datetime) -> bool:
    """Check for stalls after each Shanghai session has had four minutes to start."""
    hm = now.hour, now.minute
    return now.weekday() < 5 and ((9, 34) <= hm <= (11, 30) or (13, 4) <= hm <= (15, 0))


def status(url, timeout=8):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except Exception:
        return 0


def main() -> int:
    now = datetime.now(SH)
    issues = []
    report = {"at": now.strftime("%Y-%m-%d %H:%M:%S"), "issues": issues}

    # --- services -------------------------------------------------------------
    for unit in ("astock-live", "astock-live-loop"):
        state = subprocess.run(["systemctl", "is-active", unit],
                               capture_output=True, text=True).stdout.strip()
        report[unit] = state
        if state != "active":
            issues.append("%s=%s" % (unit, state))

    # --- kernel + tunnel ------------------------------------------------------
    report["health"] = status("http://127.0.0.1:18765/v2/health")
    # The reverse tunnel on 18788 was the LLM path before the provider became
    # reachable directly. It is reported but no longer raises an issue: on
    # 2026-12-01 the relay was up while its upstream had been refusing connections
    # since 2026-11-30 15:16, nothing was connecting to it, and `llm_chat` below
    # answered 200 against the real endpoint in the same run. Keeping it a hard
    # failure would have left the probe red forever for a path nothing uses.
    report["tunnel"] = status("http://127.0.0.1:18788/v1/models", timeout=5)
    if report["health"] != 200:
        issues.append("health=%s" % report["health"])
    if report["tunnel"] not in (401, 200):
        report["tunnel_note"] = "unused: LLM reaches the provider directly"

    # --- rounds ---------------------------------------------------------------
    c = sqlite3.connect("file:/var/lib/astock-live/intraday.sqlite3?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    last = c.execute("""SELECT round_id, started_at, finished_at, ai_ok, ai_error,
                               trade_count, equity_cents
                        FROM round ORDER BY started_at DESC LIMIT 1""").fetchone()
    report["round"] = last["round_id"] if last else None
    report["round_age_s"] = None
    if last:
        stamp = datetime.fromisoformat(last["finished_at"].replace("Z", "+00:00"))
        age = (now - stamp.astimezone(SH)).total_seconds()
        report["round_age_s"] = int(age)
        if is_session_stale_check_active(now) and age > 480:
            issues.append("round_stale=%ds" % age)
        report["rounds_today"] = c.execute(
            "SELECT COUNT(*) FROM round WHERE substr(round_id,1,10)=?",
            (now.strftime("%Y-%m-%d"),)).fetchone()[0]
        report["trades_today"] = c.execute(
            "SELECT COUNT(*) FROM trade WHERE substr(created_at,1,10)=?",
            (now.strftime("%Y-%m-%d"),)).fetchone()[0]

    # --- AI -------------------------------------------------------------------
    recent = c.execute("""SELECT ai_ok, ai_error FROM round
                          ORDER BY started_at DESC LIMIT 3""").fetchall()
    hard = sum(1 for row in recent if row["ai_ok"] == 0 and row["ai_error"] == "no_advice")
    report["ai_hard_last3"] = hard
    if hard >= 2:
        issues.append("ai_no_advice=%d/3" % hard)

    # --- ledger ---------------------------------------------------------------
    acc = c.execute("SELECT cash_cents, initial_cash_cents FROM account").fetchone()
    slot_total = c.execute("SELECT COALESCE(SUM(cash_cents),0) FROM slot_book").fetchone()[0]
    report["cash"] = acc["cash_cents"]
    report["slot_cash_sum"] = slot_total
    if slot_total != acc["cash_cents"]:
        issues.append("slot_cash_mismatch=%d" % (slot_total - acc["cash_cents"]))

    # The three checks above are only two of the four the kernel already knows how
    # to make. `/v2/live/reconcile` additionally replays every fill to rebuild the
    # cash balance and every position, and on 2026-12-01 it was reporting three
    # real disagreements (a 620.11 CNY cash gap, plus a phantom 2,700-share holding
    # and a phantom -3,600-share sale) that no probe had ever looked at. A ledger
    # that disagrees with its own trade history is not a monitorable system, so the
    # kernel's own verdict is now a hard failure here.
    reconcile = {"ok": None, "issues": []}
    try:
        with urllib.request.urlopen("http://127.0.0.1:18765/v2/live/reconcile",
                                    timeout=20) as response:
            reconcile = json.loads(response.read().decode())
    except Exception as error:
        reconcile["error"] = type(error).__name__
    report["reconcile_ok"] = reconcile.get("ok")
    report["reconcile_issues"] = reconcile.get("issues") or []
    if reconcile.get("ok") is False:
        for item in reconcile.get("issues") or []:
            issues.append("ledger_%s:%s(stored=%s rebuilt=%s)" % (
                item.get("kind"), item.get("subject") or "-",
                item.get("stored"), item.get("rebuilt")))
    elif reconcile.get("ok") is None:
        issues.append("reconcile_unavailable=%s" % reconcile.get("error", "unknown"))

    # --- LLM provider ---------------------------------------------------------
    # A 502 from the upstream means every account is in rate-limit cooldown, which
    # silently removes the AI from every round. That is what happened on
    # 2026-11-24..26. This probe is the only check that exercises the path the
    # rounds actually use (`ASTOCK_LLM_BASE`), which is why it, not `tunnel`, is
    # what raises an issue.
    try:
        base = os.environ.get("ASTOCK_LLM_BASE", "").rstrip("/")
        key = os.environ.get("ASTOCK_LLM_KEY", "")
        model = os.environ.get("ASTOCK_LLM_MODEL", "")
        missing = [name for name, value in
                   (("base", base), ("key", key), ("model", model)) if not value]
        if missing:
            report["llm_chat"] = "config_missing"
            issues.append("llm_config_missing=%s" % "+".join(missing))
            raise RuntimeError("llm configuration missing")
        body = json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": "ok"}],
            "max_tokens": 4,
        }).encode()
        req = urllib.request.Request(base + "/chat/completions", data=body,
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=20) as response:
            report["llm_chat"] = response.status
    except urllib.error.HTTPError as error:
        report["llm_chat"] = error.code
        issues.append("llm_unavailable=%s" % error.code)
    except Exception as error:
        if report.get("llm_chat") != "config_missing":
            report["llm_chat"] = "%s" % type(error).__name__
            issues.append("llm_unavailable=%s" % type(error).__name__)

    # --- storage --------------------------------------------------------------
    wal = "/var/lib/astock-live/intraday.sqlite3-wal"
    report["wal_mb"] = round(os.path.getsize(wal) / 1e6) if os.path.exists(wal) else 0
    if report["wal_mb"] > 900:
        issues.append("wal=%dMB" % report["wal_mb"])
    df = subprocess.run(["df", "-h", "/"], capture_output=True, text=True).stdout
    report["disk_used"] = df.splitlines()[-1].split()[4] if df else "?"

    # --- daily table ----------------------------------------------------------
    d = sqlite3.connect("file:/var/lib/astock-live/daily.sqlite3?mode=ro", uri=True)
    bad = d.execute("""SELECT COUNT(*) FROM (
            SELECT day FROM bar GROUP BY day
            HAVING SUM(CASE WHEN volume_shares>0 THEN 1 ELSE 0 END) * 10 < COUNT(*))""").fetchone()[0]
    report["bad_bar_days"] = bad
    if bad:
        issues.append("placeholder_bar_days=%d" % bad)

    # --- history file ---------------------------------------------------------
    # The daily refresh failed every session from 2026-11-27 to 11-30 and nothing
    # noticed: each round still reported history_status=ok because the file was
    # only *one* session behind, and the stale one zeroes every trend factor the
    # next morning. Two facts catch it: whether the last refresh succeeded, and
    # whether the file covers the previous closed session.
    try:
        calendar = json.loads(open("/opt/astock-live/data/calendar-2026-v1.json").read())
        history = json.loads(open("/opt/astock-live/history-closes.json").read())
        holidays = set()
        for item in calendar["holidays"]:
            first = date.fromisoformat(item["start"])
            last = date.fromisoformat(item["end"])
            while first <= last:
                holidays.add(first)
                first += timedelta(days=1)
        now = datetime.now(SH)
        today = now.date()
        # The session whose close is the newest one that *should* be in the file:
        # today's own close only arrives once the post-close refresh has run.
        previous = today - timedelta(days=1)
        floor = date.fromisoformat(calendar["coverage_start"])
        while previous >= floor and (previous.weekday() >= 5 or previous in holidays):
            previous -= timedelta(days=1)
        through = history.get("through_day")
        report["history_through_day"] = through
        report["history_expected"] = previous.isoformat() if previous >= floor else None
        report["history_symbols"] = len(history.get("per_symbol") or {})
        # Allow the refresh its window: today's close is not expected until after
        # 16:00. Anything older than the previous closed session is a real gap.
        report["history_stale"] = bool(through and previous >= floor and through < previous.isoformat())
        if report["history_stale"]:
            issues.append("history_stale through=%s expected>=%s" % (through, previous.isoformat()))
    except (OSError, ValueError, KeyError, TypeError) as error:
        report["history_stale"] = "unreadable"
        issues.append("history_unreadable=%s" % type(error).__name__)

    # A refresh that keeps failing is the leading indicator; the stale file is the
    # lagging one. `failed` is sticky, so it is reported on every probe until a run
    # succeeds -- which is the point.
    refresh = subprocess.run(["systemctl", "show", "astock-history-refresh.service",
                              "-p", "Result", "--value"],
                             capture_output=True, text=True).stdout.strip()
    report["history_refresh"] = refresh or "unknown"
    if refresh in ("failed", "exit-code", "signal", "timeout", "unknown"):
        issues.append("history_refresh=%s" % refresh)

    # --- evolution pipeline ---------------------------------------------------
    # The daily close research has run every session and produced proposals every
    # time, yet nothing ever advanced, and that was invisible: a proposal only
    # becomes a trial when an archive exists for its formation day *and* for a later
    # day, and a trial only accumulates evidence on days whose market state matches
    # the policy. A `weak_entry_buffer` policy cannot move a risk_on session, so a
    # trial can collect for months with a zero difference on both arms.
    #
    # Two facts make that visible: whether a candidate is stuck without enough
    # effective days, and whether the newest review produced any candidate at all.
    try:
        import glob as _glob

        root = "/var/lib/astock-live-evolution"
        trials = []
        for trial_path in sorted(_glob.glob(root + "/trials/*.json")):
            try:
                trial = json.loads(open(trial_path).read())
            except (OSError, ValueError):
                continue
            trials.append(trial)
        collecting = [t for t in trials if t.get("status") == "collecting"]
        blocked = [t for t in trials if t.get("status") == "blocked"]
        report["evolution_trials"] = len(trials)
        report["evolution_collecting"] = len(collecting)
        # The most advanced trial decides whether the pipeline is making progress.
        best = None
        for trial in collecting:
            effective = trial.get("forward_days") or 0
            required = trial.get("required_days") or 0
            flat = trial.get("flat_forward_days") or 0
            if best is None or effective > best[1]:
                best = (trial.get("candidate_id"), effective, required, flat,
                        str((trial.get("policy") or {}).get("kind")))
        if best is not None:
            report["evolution_best"] = {"candidate": best[0], "effective_days": best[1],
                                        "required_days": best[2], "flat_days": best[3],
                                        "policy": best[4]}
        reviews = sorted(_glob.glob(root + "/reviews/*.json"))
        if reviews:
            newest = json.loads(open(reviews[-1]).read())
            candidates = ((newest.get("model_review") or {}).get("candidates") or [])
            report["evolution_newest_review"] = reviews[-1].rsplit("/", 1)[-1][:-5]
            report["evolution_candidates"] = len(candidates)
            report["evolution_review_status"] = newest.get("model_review_status")
        # Blocked for a week with no effective day is a policy/market mismatch, not
        # a waiting problem, and only a human decision can change the policy set.
        if collecting:
            stalled = [t for t in collecting
                       if (t.get("forward_days") or 0) == 0
                       and (t.get("flat_forward_days") or 0) >= 5]
            if stalled:
                issues.append("evolution_no_effective_days=%d" % len(stalled))
    except (OSError, ValueError, KeyError, TypeError) as error:
        report["evolution"] = "unreadable:%s" % type(error).__name__

    print(json.dumps(report, ensure_ascii=False, default=str))
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
