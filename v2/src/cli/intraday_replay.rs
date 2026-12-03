//! Replay identical round inputs through two independent in-memory ledgers.
use crate::intraday::{CreateAccountRequest, IntradayStore, ResearchEntryPolicy, RunRoundRequest};
use chrono::{DateTime, FixedOffset, NaiveDate, Timelike};
use serde::Deserialize;
use serde_json::json;
use std::{
    error::Error,
    io::{self, BufRead},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Experiment {
    initial_cash_cents: i64,
    formed_on: String,
    policy: ResearchEntryPolicy,
    #[serde(default)]
    diagnostic: bool,
}

pub(super) fn run(args: &[String]) -> i32 {
    const USAGE: &str = "usage: astock-v2 replay-intraday < experiment.jsonl";
    match args {
        [] => match replay(io::stdin().lock()) {
            Ok(report) => {
                println!("{report}");
                0
            }
            Err(error) => {
                eprintln!("replay-intraday: {error}");
                1
            }
        },
        [flag] if matches!(flag.as_str(), "-h" | "--help") => {
            println!("{USAGE}");
            0
        }
        _ => {
            eprintln!("{USAGE}");
            2
        }
    }
}

fn replay(input: impl BufRead) -> Result<serde_json::Value, Box<dyn Error>> {
    let mut lines = input.lines();
    let experiment: Experiment = serde_json::from_str(&lines.next().ok_or("missing experiment")??)?;
    let formation = NaiveDate::parse_from_str(&experiment.formed_on, "%Y-%m-%d")?;
    let mut baseline = IntradayStore::open(":memory:")?;
    let mut candidate = IntradayStore::open(":memory:")?;
    let create = CreateAccountRequest {
        initial_cash_cents: experiment.initial_cash_cents,
        created_at: None,
    };
    baseline.create_account(&create)?;
    candidate.create_account(&create)?;
    let shanghai = FixedOffset::east_opt(8 * 3600).unwrap();
    let mut previous_time: Option<DateTime<FixedOffset>> = None;
    let mut prior: Option<RunRoundRequest> = None;
    let mut day = None;
    let mut equity = [experiment.initial_cash_cents; 2];
    let mut start_equity = equity;
    let mut peak = equity;
    let mut drawdown = [0; 2];
    let mut trades = [0; 2];
    let mut buy_count = [0; 2];
    let mut rounds = 0;
    let mut buckets = std::collections::BTreeSet::new();
    let mut report = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    for line in lines {
        let mut request: RunRoundRequest = serde_json::from_str(&line?)?;
        let timestamp = DateTime::parse_from_rfc3339(&request.quote_time)?.with_timezone(&shanghai);
        if previous_time.is_some_and(|past| past >= timestamp)
            || !seen.insert(request.round_id.clone())
        {
            return Err(
                "rounds require unique IDs and strictly increasing observation times".into(),
            );
        }
        let preceding_gap = previous_time.map(|past| (timestamp - past).num_seconds());
        previous_time = Some(timestamp);
        request.quote_time = timestamp.to_rfc3339();
        let next_day = timestamp.date_naive();
        if day != Some(next_day) {
            if let Some(done) = day {
                report.push(day_result(
                    done,
                    DayOutcome {
                        start: start_equity,
                        end: equity,
                        trades,
                        buys: buy_count,
                        drawdown,
                        rounds,
                        buckets: buckets.len(),
                    },
                ));
            }
            day = Some(next_day);
            prior = None;
            start_equity = equity;
            peak = equity;
            drawdown = [0; 2];
            trades = [0; 2];
            buy_count = [0; 2];
            rounds = 0;
            buckets.clear();
        }
        if let Some(slot) = coverage_slot(&timestamp) {
            buckets.insert(slot);
        }
        let policy = if next_day > formation || (experiment.diagnostic && next_day == formation) {
            experiment.policy
        } else {
            ResearchEntryPolicy::Baseline
        };
        let eligible = prior
            .as_ref()
            .filter(|_| preceding_gap.is_some_and(|gap| (60..=420).contains(&gap)));
        let outcomes = [
            baseline.run_forward_research_round(
                &request,
                eligible,
                ResearchEntryPolicy::Baseline,
            )?,
            candidate.run_forward_research_round(&request, eligible, policy)?,
        ];
        for (i, outcome) in outcomes.iter().enumerate() {
            equity[i] = outcome
                .account
                .equity_cents
                .ok_or("missing closing marks")?;
            peak[i] = peak[i].max(equity[i]);
            if peak[i] > 0 {
                drawdown[i] = drawdown[i]
                    .max(((peak[i] - equity[i]) as i128 * 10_000 / peak[i] as i128) as i64);
            }
            trades[i] += outcome.trades.len();
            buy_count[i] += outcome
                .trades
                .iter()
                .filter(|trade| trade.side == "buy")
                .count();
        }
        prior = Some(request);
        rounds += 1;
    }
    let last_day = day.ok_or("no round data")?;
    report.push(day_result(
        last_day,
        DayOutcome {
            start: start_equity,
            end: equity,
            trades,
            buys: buy_count,
            drawdown,
            rounds,
            buckets: buckets.len(),
        },
    ));
    Ok(json!({
        "formed_on": experiment.formed_on.to_string(), "policy": experiment.policy,
        "diagnostic": experiment.diagnostic, "fill_timing": "next_executable_snapshot",
        "days": report,
    }))
}

/// The replay follows the live loop's three-minute boundaries. A round can be
/// a little early or late (AI and quote fetching take time), so floor-dividing
/// the minute put two adjacent rounds in one bucket and left another empty.
/// Round to the nearest scheduled slot instead, then clamp a closing round to
/// the last slot of its session.
fn coverage_slot(timestamp: &DateTime<FixedOffset>) -> Option<u32> {
    const MORNING_OPEN: u32 = 9 * 3600 + 30 * 60;
    const MORNING_LAST: u32 = 11 * 3600 + 27 * 60;
    const AFTERNOON_OPEN: u32 = 13 * 3600;
    const AFTERNOON_LAST: u32 = 14 * 3600 + 57 * 60;

    let minutes = timestamp.hour() * 60 + timestamp.minute();
    let morning = (570..690).contains(&minutes);
    let afternoon = (780..900).contains(&minutes);
    if !morning && !afternoon {
        return None;
    }
    let seconds = timestamp.hour() * 3600 + timestamp.minute() * 60 + timestamp.second();
    let rounded = ((seconds + 90) / 180) * 180;
    Some(if morning {
        rounded.clamp(MORNING_OPEN, MORNING_LAST)
    } else {
        rounded.clamp(AFTERNOON_OPEN, AFTERNOON_LAST)
    })
}

/// One replayed day's per-slot totals.
///
/// Five of the six arrays are `[i64; 2]` (or `[usize; 2]`) indexed by slot, so
/// the old positional signature accepted `start` where `end` belonged and
/// produced a plausible return series from the wrong pair of prices. Naming
/// each field makes the slot index the only positional thing left.
struct DayOutcome {
    start: [i64; 2],
    end: [i64; 2],
    trades: [usize; 2],
    buys: [usize; 2],
    drawdown: [i64; 2],
    /// Rounds the archive held for this day, and how many scheduled slots they
    /// covered. Both are properties of the day, not of a slot.
    rounds: usize,
    buckets: usize,
}

fn day_result(day: NaiveDate, outcome: DayOutcome) -> serde_json::Value {
    let DayOutcome {
        start,
        end,
        trades,
        buys,
        drawdown,
        rounds,
        buckets,
    } = outcome;
    let returns = (0..2)
        .map(|i| (start[i] > 0).then(|| (end[i] - start[i]) as f64 * 10_000.0 / start[i] as f64))
        .collect::<Vec<_>>();
    json!({ "day": day.to_string(), "start_equity_cents": start, "end_equity_cents": end,
        "fills": trades, "buys": buys, "max_drawdown_bps": drawdown, "rounds": rounds, "covered_buckets": buckets, "return_bps": returns })
}

#[cfg(test)]
mod tests {
    use super::coverage_slot;
    use chrono::DateTime;

    fn slot(text: &str) -> Option<u32> {
        coverage_slot(&DateTime::parse_from_rfc3339(text).unwrap())
    }

    #[test]
    fn coverage_aligns_to_nearest_scheduled_three_minute_slot() {
        assert_eq!(slot("2026-11-25T13:14:18+08:00"), Some(13 * 3600 + 15 * 60));
        assert_eq!(slot("2026-11-25T13:12:09+08:00"), Some(13 * 3600 + 12 * 60));
        assert_eq!(slot("2026-11-26T10:46:47+08:00"), Some(10 * 3600 + 48 * 60));
        assert_eq!(slot("2026-11-26T11:22:28+08:00"), Some(11 * 3600 + 21 * 60));
        assert_eq!(slot("2026-11-25T13:22:28+08:00"), Some(13 * 3600 + 21 * 60));
    }

    #[test]
    fn coverage_stays_inside_the_two_sessions() {
        assert_eq!(slot("2026-11-26T09:30:00+08:00"), Some(9 * 3600 + 30 * 60));
        assert_eq!(slot("2026-11-26T11:29:59+08:00"), Some(11 * 3600 + 27 * 60));
        assert_eq!(slot("2026-11-26T13:00:00+08:00"), Some(13 * 3600));
        assert_eq!(slot("2026-11-26T14:59:59+08:00"), Some(14 * 3600 + 57 * 60));
        assert_eq!(slot("2026-11-26T09:29:59+08:00"), None);
        assert_eq!(slot("2026-11-26T11:30:00+08:00"), None);
        assert_eq!(slot("2026-11-26T12:59:59+08:00"), None);
        assert_eq!(slot("2026-11-26T15:00:00+08:00"), None);
    }
}
