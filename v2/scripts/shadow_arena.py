#!/usr/bin/env python3
"""Multi-shadow arena with immutable hard-risk gates and graduated promotion.

Paired daily trial results are the only evidence used here. State and
leaderboard are written atomically; state remains the source of truth and a
leaderboard can always be rebuilt from it.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any

ALLOWED_POLICY_KINDS = {"weak_entry_buffer", "weak_entry_pause", "steady_hold_buffer"}
FORBIDDEN_KEYS = {"t_plus_one", "st_filter", "min_buy_notional", "limit_up",
                  "limit_down", "single_name_cap", "hard_stop"}
SHADOW_MIN_DAYS = 5
SHADOW_MIN_EXCESS_BPS = 50.0
SHADOW_MIN_WIN_RATE = 0.60
MAX_DRAWDOWN_WORSENING_BPS = 50.0
CANARY_MIN_DAYS = 5
CANARY_MIN_EXCESS_BPS = 30.0
ROLLBACK_EXCESS_BPS = -150.0
ROLLBACK_DD_WORSENING_BPS = 200.0
STATUS_PRIORITY = {"live": 0, "canary": 1, "shadow": 2, "rolled_back": 3, "retired": 4}
STATUSES = set(STATUS_PRIORITY)


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("numeric arena metrics must be finite numbers")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("numeric arena metrics must be finite numbers")
    return number


def validate_arena_policy(policy: dict) -> dict:
    """Return a normalized policy or reject anything touching a hard risk gate."""
    if not isinstance(policy, Mapping) or FORBIDDEN_KEYS.intersection(policy):
        raise ValueError("arena policy touches a forbidden hard-risk gate")
    kind = policy.get("kind")
    if kind not in ALLOWED_POLICY_KINDS:
        raise ValueError("unsupported arena policy kind")
    if kind == "weak_entry_pause":
        if set(policy) != {"kind"}:
            raise ValueError("weak_entry_pause takes no parameters")
        return {"kind": kind}
    key = "points" if kind == "weak_entry_buffer" else "buffer"
    limit = 15 if kind == "weak_entry_buffer" else 20
    if set(policy) != {"kind", key} or type(policy.get(key)) is not int:
        raise ValueError(f"{kind} requires integer {key} only")
    if not 1 <= policy[key] <= limit:
        raise ValueError(f"{key} must be in 1..{limit}")
    return {"kind": kind, key: policy[key]}


def _empty_state() -> dict:
    return {"version": 1, "candidates": {}, "transitions": []}


def load_arena_state(root: Path) -> dict:
    path = Path(root) / "arena" / "state.json"
    if not path.exists():
        return _empty_state()
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("candidates"), dict):
        raise ValueError("invalid arena state")
    state = _empty_state()
    state["candidates"] = value["candidates"]
    state["transitions"] = value.get("transitions", [])
    return state


def record_shadow_day(state: dict, *, candidate_id: str, policy: dict, day: str,
                      paired_return_bps: float, shadow_drawdown_bps: float,
                      baseline_drawdown_bps: float, fills: int = 0) -> dict:
    """Upsert one candidate-day; re-reading a trial cannot double-count it."""
    if not isinstance(candidate_id, str) or not candidate_id:
        raise ValueError("candidate_id is required")
    date.fromisoformat(day)
    normalized = validate_arena_policy(policy)
    excess = _number(paired_return_bps)
    shadow_dd = _number(shadow_drawdown_bps)
    baseline_dd = _number(baseline_drawdown_bps)
    if shadow_dd < 0 or baseline_dd < 0:
        raise ValueError("drawdowns must be non-negative")
    if type(fills) is not int or fills < 0:
        raise ValueError("fills must be a non-negative integer")
    candidates = state.setdefault("candidates", {})
    state.setdefault("transitions", [])
    candidate = candidates.setdefault(candidate_id, {
        "candidate_id": candidate_id, "policy": normalized, "status": "shadow",
        "status_since": day, "days": {}, "stage_metrics": {},
    })
    if candidate["policy"] != normalized:
        raise ValueError("candidate policy cannot change within an arena run")
    if candidate["status"] == "retired":
        raise ValueError("retired candidates are immutable")
    candidate["days"][day] = {
        "day": day, "paired_return_bps": excess,
        "shadow_drawdown_bps": shadow_dd, "baseline_drawdown_bps": baseline_dd,
        "fills": fills,
    }
    return candidate


def _state_snapshot(state: dict) -> dict:
    """Canonical state excluding append-only events, for replay comparisons."""
    return {key: value for key, value in state.items() if key != "transitions"}


def _metrics(candidate: dict, day: str) -> dict:
    rows = [row for key, row in sorted(candidate["days"].items()) if key <= day]
    excesses = [row["paired_return_bps"] for row in rows]
    trailing = sum(excesses[-3:]) if len(excesses) >= 3 else None
    worst_worsening = max(
        (row["shadow_drawdown_bps"] - row["baseline_drawdown_bps"] for row in rows),
        default=0.0,
    )
    return {
        "days": len(rows), "cum_excess_bps": sum(excesses),
        "win_rate": (sum(value > 0 for value in excesses) / len(excesses)
                     if excesses else 0.0),
        "max_dd_bps": max((row["shadow_drawdown_bps"] for row in rows), default=0.0),
        "max_dd_worsening_bps": worst_worsening,
        "trailing_3_excess_bps": trailing,
        "latest_day": rows[-1]["day"] if rows else None,
    }


def _transition(state: dict, candidate: dict, to_status: str, day: str,
                reasons: list[str]) -> dict:
    event = {"candidate_id": candidate["candidate_id"],
             "from": candidate["status"], "to": to_status, "day": day,
             "reasons": reasons, "metrics": _metrics(candidate, day)}
    candidate["status"] = to_status
    candidate["status_since"] = day
    state["transitions"].append(event)
    return event


def evaluate_transitions(state: dict, day: str,
                         *, shadow_min_days: int = SHADOW_MIN_DAYS,
                         shadow_min_excess_bps: float = SHADOW_MIN_EXCESS_BPS,
                         shadow_min_win_rate: float = SHADOW_MIN_WIN_RATE,
                         max_drawdown_worsening_bps: float = MAX_DRAWDOWN_WORSENING_BPS,
                         canary_min_days: int = CANARY_MIN_DAYS,
                         canary_min_excess_bps: float = CANARY_MIN_EXCESS_BPS,
                         rollback_excess_bps: float = ROLLBACK_EXCESS_BPS,
                         rollback_dd_worsening_bps: float = ROLLBACK_DD_WORSENING_BPS) -> list[dict]:
    """Apply circuit breakers before promotions; stale evidence never promotes."""
    date.fromisoformat(day)
    replay = {"version": state.get("version", 1),
              "candidates": json.loads(json.dumps(state.get("candidates", {}))),
              "transitions": list(state.get("transitions", []))}
    events = []
    for candidate_id in sorted(list(replay.get("candidates", {}))):
        candidate = replay["candidates"][candidate_id]
        if candidate["status"] not in {"shadow", "canary", "live"}:
            continue
        observed_days = sorted(key for key in candidate["days"] if key <= day)
        # Replaying a whole trial must produce the same gates as calling this
        # once per day. Re-evaluate historical days in order, stopping when a
        # rollback has permanently ended this candidate's run.
        for observed_day in observed_days:
            if candidate["status"] == "rolled_back":
                continue
            status = candidate["status"]
            if status not in {"shadow", "canary", "live"}:
                break
            metrics = _metrics(candidate, observed_day)
            latest = candidate["days"].get(observed_day)
            if status in {"canary", "live"}:
                reasons = []
                if (metrics["trailing_3_excess_bps"] is not None
                        and metrics["trailing_3_excess_bps"] <= rollback_excess_bps):
                    reasons.append("trailing_3_day_excess")
                if (latest and latest["shadow_drawdown_bps"] - latest["baseline_drawdown_bps"]
                        >= rollback_dd_worsening_bps):
                    reasons.append("latest_day_drawdown_worsening")
                if metrics["max_dd_worsening_bps"] >= rollback_dd_worsening_bps:
                    reasons.append("max_drawdown_worsening")
                if reasons:
                    events.append(_transition(replay, candidate, "rolled_back",
                                              observed_day, reasons))
                    break
            if status == "shadow":
                stage_days = [key for key in candidate["days"] if key <= observed_day]
                if (len(stage_days) >= shadow_min_days
                        and metrics["cum_excess_bps"] >= shadow_min_excess_bps
                        and metrics["win_rate"] >= shadow_min_win_rate
                        and metrics["max_dd_worsening_bps"] <= max_drawdown_worsening_bps):
                    events.append(_transition(replay, candidate, "canary", observed_day, [
                        "shadow_days", "shadow_excess", "shadow_win_rate", "drawdown_gate",
                    ]))
            elif status == "canary":
                # Backfilled trials may skip evaluation dates. The five-day
                # canary window is the first five *observed paired days* after
                # promotion, not five consecutive calendar dates.
                since = candidate.get("status_since", observed_day)
                stage_keys = [key for key in observed_days if since < key <= observed_day]
                stage_days = stage_keys
                stage_excess = sum(candidate["days"][key]["paired_return_bps"]
                                   for key in stage_days)
                if (len(stage_days) >= canary_min_days
                        and stage_excess >= canary_min_excess_bps
                        and metrics["max_dd_worsening_bps"] <= max_drawdown_worsening_bps):
                    events.append(_transition(replay, candidate, "live", observed_day, [
                        "canary_days", "canary_excess", "drawdown_gate",
                    ]))
    existing = state.get("transitions", [])
    new_events = []
    consumed = 0
    for event in events:
        if consumed < len(existing) and event == existing[consumed]:
            consumed += 1
        else:
            new_events.append(event)
    state["transitions"].extend(new_events)
    state["candidates"] = replay["candidates"]
    return new_events


def build_leaderboard(state: dict, day: str) -> dict:
    date.fromisoformat(day)
    candidates = []
    for candidate_id, candidate in state.get("candidates", {}).items():
        metrics = _metrics(candidate, day)
        status = candidate["status"]
        candidates.append({
            "candidate_id": candidate_id, "policy": candidate["policy"],
            "status": status, "status_since": candidate.get("status_since"),
            **metrics, "allocation_bps": {"live": 10000, "canary": 2000}.get(status, 0),
        })
    candidates.sort(key=lambda row: (STATUS_PRIORITY[row["status"]],
                                     -row["cum_excess_bps"], row["candidate_id"]))
    return {"day": day, "candidates": candidates,
            "counts": {status: sum(row["status"] == status for row in candidates)
                       for status in ("live", "canary", "shadow", "rolled_back", "retired")}}


def _atomic_write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True,
                      allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _paired_days(trial: Mapping[str, Any]) -> list[dict]:
    rows = []
    for row in trial.get("days") or []:
        if not isinstance(row, Mapping):
            continue
        ret = row.get("return_bps")
        dd = row.get("max_drawdown_bps")
        fills = row.get("fills", [0, 0])
        if not (isinstance(ret, list) and len(ret) == 2
                and isinstance(dd, list) and len(dd) == 2
                and isinstance(fills, list) and len(fills) == 2):
            continue
        try:
            day = date.fromisoformat(row["day"]).isoformat()
            baseline, candidate = map(_number, ret)
            baseline_dd, shadow_dd = map(_number, dd)
            candidate_fills = fills[1]
        except (KeyError, TypeError, ValueError):
            continue
        if baseline_dd < 0 or shadow_dd < 0 or type(candidate_fills) is not int \
                or candidate_fills < 0:
            continue
        rows.append({"day": day, "return_bps": [baseline, candidate],
                     "max_drawdown_bps": [baseline_dd, shadow_dd],
                     "fills": [fills[0], candidate_fills]})
    return sorted(rows, key=lambda row: row["day"])


def sync_arena_from_trials(root: Path, day: str) -> dict:
    """Ingest valid paired trials in candidate/day order and persist the arena."""
    date.fromisoformat(day)
    state = load_arena_state(root)
    trials = []
    for path in sorted((Path(root) / "trials").glob("*.json")):
        try:
            trial = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(trial, Mapping) or not isinstance(trial.get("candidate_id"), str):
                continue
            policy = validate_arena_policy(trial.get("policy"))
            candidate_id = trial["candidate_id"]
            rows = [row for row in _paired_days(trial) if row["day"] <= day]
        except (OSError, ValueError, TypeError):
            continue
        for row in rows:
            trials.append((row["day"], candidate_id, path.name, policy, row))
    trials.sort(key=lambda item: (item[0], item[1], item[2]))
    observed: dict[tuple[str, str], str] = {}
    for row_day, candidate_id, filename, policy, row in trials:
        key = (candidate_id, row_day)
        if key in observed:
            raise ValueError(f"conflicting paired day {candidate_id}/{row_day}: "
                             f"{observed[key]} and {filename}")
        observed[key] = filename
        record_shadow_day(state, candidate_id=candidate_id, policy=policy, day=row_day,
                          paired_return_bps=row["return_bps"][1] - row["return_bps"][0],
                          shadow_drawdown_bps=row["max_drawdown_bps"][1],
                          baseline_drawdown_bps=row["max_drawdown_bps"][0],
                          fills=row["fills"][1])
    evaluate_transitions(state, day)
    leaderboard = build_leaderboard(state, day)
    arena = Path(root) / "arena"
    _atomic_write_json(arena / "state.json", state)
    _atomic_write_json(arena / "leaderboard.json", leaderboard)
    return leaderboard
