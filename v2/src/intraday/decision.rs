//! Deterministic intraday factors, decision signals and AI clamping.
//!
//! The transport layer may send real-time quotes and raw LLM output. It never
//! supplies a threshold, confidence floor, score limit or ledger effect: every
//! active value is re-clamped here and all risk gates remain in `store.rs`.

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use super::{BPS, IntradayResult, Quote, Slot, SlotBook, TRAILING_ACTIVATION_BPS, TRAILING_GIVEUP_BPS};

pub const MIN_AI_CONFIDENCE: i64 = 50;
pub const MAX_AI_BIAS: i64 = 20;
pub const MAX_ENTRY_DELTA: i64 = 15;
pub const MAX_WEIGHT_TILT_BPS: i64 = 1_000;
pub const MAX_SUGGESTION_SCORE_DELTA: i64 = 20;
pub const MAX_SUGGESTION_WEIGHT_BPS: i64 = 2_000;
pub const MAX_ADVICE_ITEMS: usize = 8;
// The live AI sees the whole tradable market, so the "do not buy" list must be
// able to name every name it actually found dangerous. At 5 the model was
// structurally forced to drop the rest: measured 11:03-11:09, 5-15 candidates
// per round carried trap risk >= 30 while only 1-2 of them ever appeared here.
pub const MAX_BLOCKED_SYMBOLS: usize = 40;
pub const MAX_TEXT_CHARS: usize = 512;
pub const MAX_RAW_ADVICE_CHARS: usize = 16_000;
const MAX_FACTOR_BPS: i64 = 1_000_000;
const VWAP_MAX_RECOVERY_BPS: i64 = 60;

/// Day gain above which a new entry is a chase, in bps of the previous close.
///
/// Measured over all 100 closed lots of the live ledger (2026-11-16 .. 12-01),
/// bucketing each entry by the gain already on the tape at its entry snapshot:
///
///   day gain   lots      net      avg     win     avg return
///   <0%           6    +62.66   +10.44   33.3%      +2.26%
///   0-2%         10   +317.50   +31.75   30.0%      +0.08%
///   2-4%         30   -892.51   -29.75   26.7%      -0.29%
///   4-6%         20 **-2,169.07 -108.45  50.0%      -1.36%**
///   6-8%          8 **-1,460.13 -182.52  37.5%      -2.61%**
///   8-9.5%        2 **-1,806.27 -903.13  50.0%     -12.88%**
///   >=9.5%       19 -1,707.23   -89.85   57.9%      -0.89%
///
/// The distribution is not merely "worse higher up" -- it turns over at 4%.
/// Every bucket at or above 4% loses money on average, and the loss deepens
/// monotonically through 8-9.5%, where the two lots averaged -12.88% each.
/// Below 2% the book was flat-to-positive. A stock that is 4%+ up has already
/// spent most of the move a breakout rule is trying to catch; the entry is then
/// paying someone else's exit, and the downside is the full retrace.
///
/// 400 bps and not 700: the earlier 7% cut only removed the 7-9.5% band, but
/// the 4-8% bands together account for -5,435 of the -8,004 realized loss, and
/// their per-lot averages are as bad or worse. This is a monotone response, not
/// a peak picked out of noise.
pub const ENTRY_CHASE_GAIN_BPS: i64 = 400;

/// Distance to the limit-up price below which a new entry is skipped, in bps.
///
/// The same 100 lots bucketed by distance-to-ceiling agree with the day-gain
/// cut and are what actually isolates the worst trades:
///
///   dist to limit   lots      net      avg     win     avg return
///   <=1%             12 **-5,053.25 -421.10  50.0%      -5.67%**
///   1-2%              2   +127.90   +63.95  50.0%      +0.18%
///   2-3%              4 **-2,086.04 -521.51  25.0%      -7.35%**
///   3-5%              9 **-1,373.66 -152.63  55.6%      -3.15%**
///   5-7%             24 -1,049.34   -43.72  33.3%      -0.38%
///   7-10%            14 **+2,766.81 +197.63  28.6%      +1.37%**
///   >10%             30   -987.47   -32.92  43.3%      +1.01%
///
/// Below 5% of the ceiling the book lost 8,385 over 27 lots; above it, 730
/// over 68. Note the win rate is *not* the problem in the bad buckets -- the
/// 0-1% bucket won half its trades and still lost 5.67% each on average. That
/// is the signature of a payoff asymmetry, not bad luck: entries parked on the
/// ceiling have a few percent of upside before they can no longer be bought and
/// a full limit-down of downside, so the stops that fire there are the deep
/// ones (002187.SZ entered 0.00% from the ceiling and closed -30.23%).
///
/// 500 bps and not the 150 that was tried first. 150 bps only catches the
/// sealed-case names and misses 002905.SZ (+7.25% day, 2.56% from ceiling,
/// -21.12%) and 002148.SZ (+4.87% day, 4.90% from ceiling, -17.59%) entirely.
pub const ENTRY_CHASE_LIMIT_DISTANCE_BPS: i64 = 500;

/// Raw advisory payload. Python may transport it but cannot make any field
/// authoritative: `apply_ai_advice` re-reads and re-bounds it in Rust.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct Advice {
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub confidence: Option<i64>,
    #[serde(default)]
    pub bias: Option<i64>,
    #[serde(default)]
    pub entry_delta: Option<i64>,
    #[serde(default)]
    pub weight_tilt_bps: Option<i64>,
    #[serde(default)]
    pub blocked_symbols: Vec<String>,
    #[serde(default)]
    pub suggestions: Vec<AdviceSuggestion>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub mode: Option<String>,
    /// An opaque LLM JSON object or a string containing that JSON. Rust parses
    /// it when structured fields are absent, and stores the original for audit.
    #[serde(default)]
    pub raw_advice: Option<Value>,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct AdviceSuggestion {
    #[serde(default)]
    pub symbol: String,
    #[serde(default)]
    pub side: String,
    #[serde(default)]
    pub score_delta: Option<i64>,
    #[serde(default)]
    pub weight_bps: Option<i64>,
    #[serde(default)]
    pub target_weight_bps: Option<i64>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub slot: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bull_case: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bear_case: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub invalidation_price_cents: Option<i64>,
}

/// A bounded suggestion. Unknown sides become inert `ignore`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ClampedSuggestion {
    pub symbol: String,
    pub side: String,
    pub score_delta: i64,
    pub weight_bps: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_weight_bps: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub slot: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bull_case: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bear_case: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub invalidation_price_cents: Option<i64>,
}

impl ClampedSuggestion {
    pub fn matches_slot(&self, slot: Slot) -> bool {
        match self.slot.as_deref() {
            Some("steady") => slot == Slot::Steady,
            Some("aggressive") => slot == Slot::Aggressive,
            _ => true,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct SignalBaseline {
    pub compared: usize,
    pub side_changed: usize,
    pub fills: Vec<FillBaseline>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct FillBaseline {
    pub slot: Slot,
    pub symbol: String,
    pub side: String,
    pub without_ai: String,
}

/// The sole AI effect for one round. `accepted=false` is neutral by construction.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AiApplication {
    pub round_id: String,
    pub model: String,
    pub raw_advice: String,
    pub accepted: bool,
    pub clamped: bool,
    pub confidence: i64,
    pub reason: String,
    pub bias: i64,
    pub entry_delta: i64,
    pub weight_tilt_bps: i64,
    pub blocked_symbols: Vec<String>,
    pub suggestions: Vec<ClampedSuggestion>,
    pub clamped_fields: Vec<String>,
    pub ai_error: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub signal_baseline: Option<SignalBaseline>,
    #[serde(default)]
    pub mode: String,
    /// The model's own stated basis, when it gives one. Both prompts ask for
    /// `market_state.evidence` / `counterpoint`; persisting it is what lets a
    /// close review check *why* a round decided what it did instead of reading
    /// the prose `reason` for hints.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub market_state: Option<MarketState>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct MarketState {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub evidence: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub counterpoint: Option<String>,
}

impl AiApplication {
    pub fn neutral(round_id: &str, reason: &str) -> Self {
        Self {
            round_id: round_id.to_string(),
            model: "none".into(),
            raw_advice: "null".into(),
            accepted: false,
            clamped: false,
            confidence: 0,
            reason: reason.into(),
            bias: 0,
            entry_delta: 0,
            weight_tilt_bps: 0,
            blocked_symbols: Vec::new(),
            suggestions: Vec::new(),
            clamped_fields: Vec::new(),
            ai_error: Some(reason.into()),
            signal_baseline: None,
            mode: "advisory".into(),
            market_state: None,
        }
    }

    pub fn ai_ok(&self) -> bool {
        self.accepted && self.ai_error.is_none()
    }

    pub fn is_deep(&self) -> bool {
        self.ai_ok() && self.mode == "deep"
    }

    pub fn effective_confidence(&self) -> i64 {
        if self.ai_ok() {
            self.confidence
        } else {
            0
        }
    }

    pub fn effective_bias(&self) -> i64 {
        if self.ai_ok() {
            self.bias
        } else {
            0
        }
    }

    pub fn effective_entry_delta(&self) -> i64 {
        if self.ai_ok() {
            self.entry_delta
        } else {
            0
        }
    }

    pub fn effective_weight_tilt_bps(&self) -> i64 {
        if self.ai_ok() {
            self.weight_tilt_bps
        } else {
            0
        }
    }

    pub fn active_blocked_symbols(&self) -> &[String] {
        if self.ai_ok() {
            &self.blocked_symbols
        } else {
            &[]
        }
    }

    pub fn active_suggestions(&self) -> &[ClampedSuggestion] {
        if self.ai_ok() {
            &self.suggestions
        } else {
            &[]
        }
    }
}

/// Explicit factors from one snapshot. `None` means the input did not carry
/// the fact; no zero, previous close, volume or amount is substituted for it.
///
/// `Default` is derived rather than written out: every field's default is its
/// own type's (`None`, `0`, `false`, empty), which is exactly "no factor was
/// measurable", so the hand-written impl said nothing the derive does not.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct FactorBreakdown {
    pub momentum_prev_close_bps: Option<i64>,
    pub momentum_open_bps: Option<i64>,
    pub intraday_position_bps: Option<i64>,
    pub volume_ratio_bps: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub vwap_distance_bps: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pulse_volume_ratio_bps: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub main_force_state: Option<String>,
    pub amplitude_bps: Option<i64>,
    pub limit_distance_bps: Option<i64>,
    pub kbar_body_bps: Option<i64>,
    pub kbar_range_bps: Option<i64>,
    pub kbar_lower_wick_bps: Option<i64>,
    pub kbar_upper_wick_bps: Option<i64>,
    pub kbar_shift_bps: Option<i64>,
    pub trend_bps: Option<i64>,
    pub history_len: usize,
    pub used_history: bool,
    pub notes: Vec<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct EvaluatedQuote {
    pub slot: Slot,
    pub symbol: String,
    pub score: i64,
    pub factors: FactorBreakdown,
}

/// One candidate's durable decision signal for one slot.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct DecisionSignal {
    pub round_id: String,
    pub slot: Slot,
    pub symbol: String,
    pub score: i64,
    pub threshold: i64,
    pub reached_threshold: bool,
    pub side: String,
    pub blocked_reason: Option<String>,
    pub ai_bias: i64,
    pub ai_confidence: i64,
    pub ai_applied: bool,
    pub factors: FactorBreakdown,
    pub note: String,
    #[serde(skip)]
    pub(super) risk_exit: bool,
}

/// Clamp raw advice without any I/O. `apply_ai_advice` binds it to a round;
/// `store.rs` writes the observation inside that round's single transaction.
pub fn ai_clamp(advice: Option<Advice>) -> AiApplication {
    clamp_inner("", advice)
}

/// Bind clamped advice to one round. Failure, an unparseable raw payload or a
/// confidence below the Rust floor produces a neutral application with an
/// `ai_error`; it cannot move a score, threshold, budget or order.
pub fn apply_ai_advice(round_id: &str, advice: Option<Advice>) -> AiApplication {
    clamp_inner(round_id, advice)
}

fn clamp_inner(round_id: &str, advice: Option<Advice>) -> AiApplication {
    let Some(advice) = advice else {
        return AiApplication::neutral(round_id, "no_advice");
    };

    let mut notes = Vec::new();
    let mut errors = Vec::new();
    let (raw_map, parse_error) = raw_fields(advice.raw_advice.as_ref());
    if let Some(error) = parse_error {
        errors.push(error);
    }

    let model = advice
        .model
        .as_deref()
        .or_else(|| raw_map.get("model").and_then(Value::as_str))
        .unwrap_or("unknown");
    let reason = advice
        .reason
        .as_deref()
        .or_else(|| raw_map.get("reason").and_then(Value::as_str))
        .unwrap_or("no_reason");
    let confidence_raw = advice
        .confidence
        .or_else(|| json_i64(raw_map.get("confidence")))
        .unwrap_or(0);
    if advice.confidence.is_none() && json_i64(raw_map.get("confidence")).is_none() {
        notes.push("missing_confidence".into());
    }
    let confidence = clamp_i64(confidence_raw, 0, 100, "confidence", &mut notes);

    let bias_raw = advice
        .bias
        .or_else(|| json_i64(raw_map.get("bias")))
        .unwrap_or(0);
    let entry_raw = advice
        .entry_delta
        .or_else(|| json_i64(raw_map.get("entry_delta")))
        .unwrap_or(0);
    let tilt_raw = advice
        .weight_tilt_bps
        .or_else(|| json_i64(raw_map.get("weight_tilt_bps")))
        .unwrap_or(0);

    let mut bias = clamp_i64(bias_raw, -MAX_AI_BIAS, MAX_AI_BIAS, "bias", &mut notes);
    let mut entry_delta = clamp_i64(
        entry_raw,
        -MAX_ENTRY_DELTA,
        MAX_ENTRY_DELTA,
        "entry_delta",
        &mut notes,
    );
    let mut weight_tilt_bps = clamp_i64(
        tilt_raw,
        -MAX_WEIGHT_TILT_BPS,
        MAX_WEIGHT_TILT_BPS,
        "weight_tilt_bps",
        &mut notes,
    );

    let blocked_raw = if advice.blocked_symbols.is_empty() {
        json_strings(raw_map.get("blocked_symbols"))
    } else {
        advice.blocked_symbols.clone()
    };
    let mut seen = BTreeSet::new();
    let mut blocked_symbols = Vec::new();
    for symbol in blocked_raw {
        let symbol = truncate_chars(symbol.trim(), super::MAX_SYMBOL_CHARS);
        if symbol.is_empty() || !seen.insert(symbol.clone()) {
            continue;
        }
        blocked_symbols.push(symbol);
    }
    if blocked_symbols.len() > MAX_BLOCKED_SYMBOLS {
        notes.push(format!(
            "blocked_symbols:{}->{MAX_BLOCKED_SYMBOLS}",
            blocked_symbols.len()
        ));
        blocked_symbols.truncate(MAX_BLOCKED_SYMBOLS);
    }

    let suggestions_raw = if advice.suggestions.is_empty() {
        json_suggestions(raw_map.get("suggestions"))
    } else {
        advice.suggestions.clone()
    };
    if suggestions_raw.len() > MAX_ADVICE_ITEMS {
        notes.push(format!(
            "suggestions:{}->{MAX_ADVICE_ITEMS}",
            suggestions_raw.len()
        ));
    }
    let mut suggestions = Vec::new();
    for item in suggestions_raw.into_iter().take(MAX_ADVICE_ITEMS) {
        let symbol = truncate_chars(item.symbol.trim(), super::MAX_SYMBOL_CHARS);
        if symbol.is_empty() {
            notes.push("empty_suggestion_symbol".into());
            continue;
        }
        let side = normalize_side(&item.side, &mut notes, &symbol);
        let score_delta = clamp_i64(
            item.score_delta
                .or_else(|| json_i64(raw_map.get("score_delta")))
                .unwrap_or(0),
            -MAX_SUGGESTION_SCORE_DELTA,
            MAX_SUGGESTION_SCORE_DELTA,
            &format!("suggestion_score_delta:{symbol}"),
            &mut notes,
        );
        let weight_bps = clamp_i64(
            item.weight_bps.unwrap_or(0),
            -MAX_SUGGESTION_WEIGHT_BPS,
            MAX_SUGGESTION_WEIGHT_BPS,
            &format!("suggestion_weight_bps:{symbol}"),
            &mut notes,
        );
        // Two spellings for one intent is a trap: the prompt asked for
        // `target_weight_bps`, the model kept answering `weight_bps` (0 of 173
        // suggestions carried the former today), and the deep-mode path that
        // lets a named buy exceed the position cap never ran. A non-negative
        // `weight_bps` on a buy is read as the target weight it plainly means,
        // so the intent survives either spelling.
        let target_weight_bps = item
            .target_weight_bps
            .or_else(|| item.weight_bps.filter(|weight| *weight > 0))
            .map(|w| w.clamp(0, 10_000));
        // Keep the suggestion for audit, but an ignored side must be inert.
        let (score_delta, weight_bps, target_weight_bps) = if side == "ignore" {
            (0, 0, None)
        } else {
            (score_delta, weight_bps, target_weight_bps)
        };
        let reason_text = item
            .reason
            .as_deref()
            .map(|r| truncate_chars(r.trim(), MAX_TEXT_CHARS))
            .filter(|r| !r.is_empty());
        let slot_filter = item
            .slot
            .as_deref()
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| matches!(s.as_str(), "steady" | "aggressive"));
        suggestions.push(ClampedSuggestion {
            symbol,
            side,
            score_delta,
            weight_bps,
            target_weight_bps,
            reason: reason_text,
            slot: slot_filter,
            bull_case: item.bull_case.as_deref()
                .map(|text| truncate_chars(text.trim(), MAX_TEXT_CHARS)),
            bear_case: item.bear_case.as_deref()
                .map(|text| truncate_chars(text.trim(), MAX_TEXT_CHARS)),
            invalidation_price_cents: item.invalidation_price_cents.filter(|price| *price > 0),
        });
    }
    let mode = match advice
        .mode
        .as_deref()
        .or_else(|| raw_map.get("mode").and_then(Value::as_str))
    {
        Some("deep") => "deep".to_string(),
        _ => "advisory".to_string(),
    };

    if confidence < MIN_AI_CONFIDENCE {
        errors.push("below_confidence_floor".into());
        notes.push("below_confidence_floor".into());
    }
    let ai_error = if errors.is_empty() {
        None
    } else {
        Some(errors.join(";"))
    };
    let accepted = ai_error.is_none();
    if !accepted {
        notes.push("fail_closed_neutral".into());
        bias = 0;
        entry_delta = 0;
        weight_tilt_bps = 0;
        blocked_symbols.clear();
        suggestions.clear();
    }

    let mut audit = advice.clone();
    audit.raw_advice = None;
    let raw_advice = match advice.raw_advice.as_ref() {
        Some(value) => serde_json::to_string(value).unwrap_or_else(|_| "\"unserializable\"".into()),
        None => serde_json::to_string(&audit).unwrap_or_else(|_| "null".into()),
    };
    let raw_advice = truncate_chars(&raw_advice, MAX_RAW_ADVICE_CHARS);
    notes.sort();
    notes.dedup();

    AiApplication {
        round_id: round_id.to_string(),
        model: truncate_chars(model, MAX_TEXT_CHARS),
        raw_advice,
        accepted,
        clamped: !notes.is_empty(),
        confidence,
        reason: truncate_chars(reason, MAX_TEXT_CHARS),
        bias,
        entry_delta,
        weight_tilt_bps,
        blocked_symbols,
        suggestions,
        clamped_fields: notes,
        signal_baseline: None,
        ai_error,
        mode,
        market_state: raw_map.get("market_state").and_then(|value| {
            let object = value.as_object()?;
            let field = |key: &str| {
                object.get(key).and_then(Value::as_str)
                    .map(|text| truncate_chars(text.trim(), MAX_TEXT_CHARS))
                    .filter(|text| !text.is_empty())
            };
            let state = MarketState { evidence: field("evidence"), counterpoint: field("counterpoint") };
            (state.evidence.is_some() || state.counterpoint.is_some()).then_some(state)
        }),
    }
}

fn raw_fields(raw: Option<&Value>) -> (BTreeMap<String, Value>, Option<String>) {
    let Some(raw) = raw else {
        return (BTreeMap::new(), None);
    };
    let parsed = match raw {
        Value::Object(_) => Some(raw.clone()),
        Value::String(text) => serde_json::from_str::<Value>(text).ok(),
        _ => None,
    };
    match parsed {
        Some(Value::Object(map)) => (map.into_iter().collect(), None),
        _ => (BTreeMap::new(), Some("raw_advice_unparseable".into())),
    }
}

fn json_i64(value: Option<&Value>) -> Option<i64> {
    match value? {
        Value::Number(number) => number.as_i64(),
        Value::String(text) => text.trim().parse().ok(),
        _ => None,
    }
}

fn json_strings(value: Option<&Value>) -> Vec<String> {
    match value {
        Some(Value::Array(items)) => items
            .iter()
            .filter_map(|item| item.as_str().map(str::to_string))
            .collect(),
        _ => Vec::new(),
    }
}

fn json_suggestions(value: Option<&Value>) -> Vec<AdviceSuggestion> {
    match value {
        Some(Value::Array(items)) => items
            .iter()
            .filter_map(|item| serde_json::from_value::<AdviceSuggestion>(item.clone()).ok())
            .collect(),
        _ => Vec::new(),
    }
}

fn clamp_i64(value: i64, low: i64, high: i64, name: &str, notes: &mut Vec<String>) -> i64 {
    let bounded = value.clamp(low, high);
    if bounded != value {
        notes.push(format!("{name}:{value}->{bounded}"));
    }
    bounded
}

fn truncate_chars(value: &str, max: usize) -> String {
    value.chars().take(max).collect()
}

fn normalize_side(side: &str, notes: &mut Vec<String>, symbol: &str) -> String {
    let normalized = side.trim().to_ascii_lowercase();
    match normalized.as_str() {
        // A declared hold can adjust the score without forcing a direction.
        "buy" | "sell" | "block" | "avoid" | "hold" => normalized,
        "" | "ignore" => "ignore".into(),
        other => {
            notes.push(format!("suggestion_side:{symbol}:{other}->ignore"));
            "ignore".into()
        }
    }
}

fn checked_bps(numerator: i128, denominator: i128) -> Option<i64> {
    if denominator <= 0 {
        return None;
    }
    let scaled = numerator.checked_mul(BPS as i128)?;
    let rounded = if scaled >= 0 {
        (scaled + denominator / 2) / denominator
    } else {
        (scaled - denominator / 2) / denominator
    };
    i64::try_from(rounded)
        .ok()
        .map(|value| value.clamp(-MAX_FACTOR_BPS, MAX_FACTOR_BPS))
}

/// Validated (traded amount in cents, shares traded) for the implied VWAP.
pub(super) fn vwap_inputs(quote: &Quote) -> Option<(i128, i128)> {
    if !quote.has_live_price()
        || quote.volume_recovery_bps.is_some_and(|bps| !(0..=VWAP_MAX_RECOVERY_BPS).contains(&bps))
    {
        return None;
    }
    let amount = i128::from(quote.amount()?);
    let shares = i128::from(quote.volume()?);
    let notional_at_last_price = i128::from(quote.price_cents) * shares;
    if notional_at_last_price > amount * 5 || amount > notional_at_last_price * 5 {
        return None;
    }
    Some((amount, shares))
}

fn vwap_distance_bps(quote: &Quote) -> Option<i64> {
    let (amount, shares) = vwap_inputs(quote)?;
    // Keep the fractional cent in amount / shares until the final bps rounding.
    checked_bps(i128::from(quote.price_cents) * shares - amount, amount)
}

/// Classify the observed price/volume pattern, not actual institutional flow.
/// Keep the thresholds in sync with the Python observer's digest.
pub fn classify_main_force(factors: &FactorBreakdown) -> &'static str {
    let (Some(mom_prev), Some(mom_open), Some(vwap), Some(intraday_pos), Some(upper_wick)) = (
        factors.momentum_prev_close_bps,
        factors.momentum_open_bps,
        factors.vwap_distance_bps,
        factors.intraday_position_bps,
        factors.kbar_upper_wick_bps,
    ) else {
        return "neutral";
    };
    let lower_wick = factors.kbar_lower_wick_bps;
    let pulse_vol = factors.pulse_volume_ratio_bps;
    let vol_ratio = factors.volume_ratio_bps;

    if (mom_prev >= 300 && vwap <= -120 && mom_open <= -30)
        || (mom_prev >= 350 && upper_wick >= 150 && intraday_pos <= 5_500)
        || (pulse_vol.is_some_and(|pulse| pulse >= 30_000)
            && mom_prev >= 250
            && (mom_open <= 0 || vwap <= -80))
    {
        "distribution"
    } else if mom_prev >= 150
        && mom_open >= 50
        && vwap >= 50
        && intraday_pos >= 6_500
        && upper_wick < 120
    {
        "markup"
    } else if (-150..=350).contains(&mom_prev)
        && vwap >= -50
        && intraday_pos >= 5_500
        && upper_wick < 150
        && (lower_wick.is_some_and(|wick| wick >= 60)
            || pulse_vol.is_some_and(|pulse| pulse >= 12_000)
            || vol_ratio.is_some_and(|volume| volume >= 12_000))
    {
        "accumulation"
    } else if (-250..=150).contains(&mom_open)
        && (-120..=30).contains(&vwap)
        && upper_wick < 120
        && (pulse_vol.is_some_and(|pulse| pulse <= 8_500)
            || (pulse_vol.is_none() && vol_ratio.is_some_and(|volume| volume <= 9_500))
            || lower_wick.is_some_and(|wick| wick >= 50))
    {
        "washout"
    } else {
        "neutral"
    }
}

/// Deterministic factor extraction. Turnover is an input to VWAP, not
/// evidence of money flow. Missing factors are never replaced with zeros.
pub fn factor_breakdown(quote: &Quote) -> FactorBreakdown {
    let mut factors = FactorBreakdown::default();
    if !quote.has_live_price() {
        factors.notes.push("no_live_price".into());
        return factors;
    }
    let price = quote.price_cents as i128;
    let prev = quote.prev_close_cents as i128;
    if prev <= 0 {
        factors.notes.push("invalid_prev_close".into());
        return factors;
    }
    factors.momentum_prev_close_bps = checked_bps(price - prev, prev);

    if let Some(open) = quote.open() {
        factors.momentum_open_bps =
            checked_bps(price - open as i128, open as i128);
    } else {
        factors.notes.push("missing_open".into());
    }

    let high = quote.high().map(|value| value as i128);
    let low = quote.low().map(|value| value as i128);
    if let (Some(high), Some(low)) = (high, low) {
        let range = high - low;
        if range > 0 {
            factors.intraday_position_bps =
                checked_bps(price - low, range);
            factors.amplitude_bps =
                checked_bps(range, prev);
            if let Some(open) = quote.open() {
                let open = open as i128;
                factors.kbar_body_bps =
                    checked_bps(price - open, open);
                factors.kbar_range_bps = checked_bps(range, open);
                // A wick is what is left outside the body, so it is measured
                // from the body's edge, not from the open: `high - open` counts
                // the body as shadow on any up day. On a trend day that opened
                // at the low and closed at the high it reported a full-range
                // upper wick (~10 000 bps), which tripped the 150 bps
                // "long upper shadow" rejection and blocked the strongest day
                // of the session. `KBars::from_bar` already does this
                // correctly; the live path had drifted from it.
                let body_top = open.max(price);
                let body_bottom = open.min(price);
                factors.kbar_lower_wick_bps =
                    checked_bps((body_bottom - low).max(0), open);
                factors.kbar_upper_wick_bps =
                    checked_bps((high - body_top).max(0), open);
                factors.kbar_shift_bps = checked_bps(2 * price - high - low, open);
            }
        } else {
            factors.notes.push("flat_or_sealed_range".into());
        }
    } else {
        factors.notes.push("missing_ohlc_range".into());
    }

    if let (Some(volume), Some(avg)) = (quote.volume(), quote.avg_volume()) {
        // `checked_bps` already scales by BPS; the caller passes the raw ratio
        // numerator. Multiplying again pushed every ratio into the
        // MAX_FACTOR_BPS clamp, pinning the volume component at full strength.
        factors.volume_ratio_bps =
            checked_bps(volume as i128, avg as i128);
        factors.notes.push("volume_used_only_for_volume_ratio".into());
    } else {
        factors.notes.push("volume_ratio_missing".into());
    }
    if quote.amount().is_some() {
        factors.notes.push("amount_audit_only".into());
    } else {
        factors.notes.push("amount_missing_audit".into());
    }

    factors.vwap_distance_bps = vwap_distance_bps(quote);
    factors.pulse_volume_ratio_bps = quote
        .pulse_volume_ratio_bps
        .filter(|ratio| *ratio >= 0)
        .map(|ratio| ratio.min(MAX_FACTOR_BPS));
    let main_force = classify_main_force(&factors);
    factors.main_force_state = Some(main_force.into());
    if main_force != "neutral" {
        factors.notes.push(format!("main_force:{main_force}"));
    }

    let up = quote.effective_limit_up() as i128;
    let down = quote.effective_limit_down() as i128;
    let distance = (up - price).min(price - down).max(0);
    factors.limit_distance_bps = checked_bps(distance, prev);
    if quote.limit_up_cents.is_none() || quote.limit_down_cents.is_none() {
        factors.notes.push("limit_fallback_board".into());
    }

    factors.history_len = quote.trailing_closes.len();
    if quote.trailing_closes.len() >= 5 {
        let closes = &quote.trailing_closes;
        let first = closes[closes.len() - 5];
        let last = closes[closes.len() - 1];
        if first > 0 && last > 0 {
            factors.trend_bps = checked_bps(last as i128 - first as i128, first as i128);
            factors.used_history = true;
            factors
                .notes
                .push("explicit_trailing_closes_used".into());
        } else {
            factors.notes.push("invalid_trailing_closes".into());
        }
    } else {
        factors
            .notes
            .push("no_trailing_history; snapshot_only_factors".into());
    }
    factors.notes.sort();
    factors.notes.dedup();
    factors
}

/// Evaluate one quote for one slot, including bounded score tilt, bias and
/// per-symbol score deltas. No advice means the deterministic baseline.
pub fn evaluate_quote(
    quote: Option<&Quote>,
    slot: Slot,
    advice: Option<&AiApplication>,
    symbol: &str,
) -> EvaluatedQuote {
    let Some(quote) = quote else {
        let mut factors = FactorBreakdown::default();
        factors.notes.push("no_live_quote".into());
        return EvaluatedQuote {
            slot,
            symbol: symbol.to_string(),
            score: 0,
            factors,
        };
    };
    let mut factors = factor_breakdown(quote);
    if !quote.has_live_price() || quote.prev_close_cents <= 0 {
        factors.notes.push("score_not_computed".into());
        factors.notes.sort();
        factors.notes.dedup();
        return EvaluatedQuote {
            slot,
            symbol: symbol.to_string(),
            score: 0,
            factors,
        };
    }
    let advice = advice.filter(|item| item.ai_ok());
    let bias = advice.map(AiApplication::effective_bias).unwrap_or(0);
    let tilt = advice
        .map(AiApplication::effective_weight_tilt_bps)
        .unwrap_or(0);
    let suggestion_delta = advice
        .map(|item| {
            item.active_suggestions()
                .iter()
                .filter(|candidate| candidate.symbol == symbol && candidate.matches_slot(slot))
                .fold(0i64, |sum, candidate| {
                    sum.saturating_add(candidate.score_delta)
                })
                .clamp(
                    -MAX_SUGGESTION_SCORE_DELTA,
                    MAX_SUGGESTION_SCORE_DELTA,
                )
        })
        .unwrap_or(0);
    let score = score_from_factors(slot, &factors, tilt, bias, suggestion_delta);
    EvaluatedQuote {
        slot,
        symbol: symbol.to_string(),
        score,
        factors,
    }
}

fn score_from_factors(
    slot: Slot,
    factors: &FactorBreakdown,
    tilt: i64,
    bias: i64,
    suggestion_delta: i64,
) -> i64 {
    // Missing factors contribute zero, matching `FactorBreakdown`'s contract:
    // `None` means the fact was absent and the factor is omitted, never a
    // full-strength negative component. Treating absence as worst-case would
    // penalise every symbol for facts the source never transports (e.g. there
    // is no `avg_volume` field in the snapshot feed).
    let get = |value: Option<i64>| value.unwrap_or(0);
    let momentum = get(factors.momentum_prev_close_bps);
    let open_momentum = get(factors.momentum_open_bps);
    // Centered intraday position: 0 bps = mid-range. Absent OHLC (a sealed or
    // untraded board) contributes 0 instead of the worst -20/-25 component.
    let position = factors
        .intraday_position_bps
        .map(|value| value - 5_000)
        .unwrap_or(0);
    let volume_ratio = factors
        .volume_ratio_bps
        .map(|value| value.saturating_sub(BPS))
        .unwrap_or(0);
    let amplitude = get(factors.amplitude_bps);
    let limit_distance = get(factors.limit_distance_bps);
    let shape = get(factors.kbar_shift_bps);
    let trend = get(factors.trend_bps);

    let (momentum_component, position_component, volume_component, shape_component, trend_component, penalty_component) =
        match slot {
            Slot::Steady => (
                (momentum / 25 + trend / 100).clamp(-40, 40),
                (position / 250).clamp(-20, 20),
                (volume_ratio / 1_000).clamp(-10, 10),
                (shape / 200).clamp(-10, 10),
                (trend / 100).clamp(-10, 10),
                -((amplitude.saturating_sub(300)) / 20).clamp(0, 20)
                    - ((100 - limit_distance) / 5).clamp(0, 20),
            ),
            Slot::Aggressive => (
                (momentum / 20 + open_momentum / 20).clamp(-50, 50),
                (position / 200).clamp(-25, 25),
                (volume_ratio / 500).clamp(-15, 20),
                (shape / 100).clamp(-20, 20),
                (trend / 50).clamp(-15, 15),
                -((amplitude.saturating_sub(1_000)) / 50).clamp(0, 10)
                    - ((100 - limit_distance) / 10).clamp(0, 10),
            ),
        };

    let tilt = tilt.clamp(-MAX_WEIGHT_TILT_BPS, MAX_WEIGHT_TILT_BPS);
    let momentum_weight = (BPS + tilt).clamp(0, 2 * BPS);
    let position_weight = (BPS - tilt / 2).clamp(0, 2 * BPS);
    let shape_weight = (BPS - tilt / 2).clamp(0, 2 * BPS);
    let trend_weight = (BPS + tilt / 2).clamp(0, 2 * BPS);
    let flat_weight = BPS;
    let weighted = momentum_component as i128 * momentum_weight as i128
        + position_component as i128 * position_weight as i128
        + volume_component as i128 * flat_weight as i128
        + shape_component as i128 * shape_weight as i128
        + trend_component as i128 * trend_weight as i128
        + penalty_component as i128 * flat_weight as i128;
    (weighted / BPS as i128 + bias as i128 + suggestion_delta as i128)
        .clamp(-100, 100) as i64
}

pub fn is_st_or_delisting_name(name: Option<&str>) -> bool {
    name.is_some_and(|name| {
        let name = name.trim().to_uppercase();
        name.contains("ST") || name.contains('退')
    })
}

/// Round-wide buy halt, evaluated on the current snapshot and pre-trade books.
pub(super) fn buy_halt_reason(
    quotes: &BTreeMap<&str, &Quote>,
    books: &[SlotBook; 2],
) -> Option<&'static str> {
    let scale = i128::from(BPS);
    let (mut total_valid, mut up_count, mut high_surge_count, mut surge_fade_count) = (0, 0, 0, 0);
    for quote in quotes.values() {
        let Some(high) = quote.high().map(i128::from) else {
            continue;
        };
        if !quote.has_live_price() || quote.prev_close_cents <= 0 {
            continue;
        }
        let price = i128::from(quote.price_cents);
        let prev_close = i128::from(quote.prev_close_cents);
        total_valid += 1;
        up_count += i64::from(price > prev_close);
        if (high - prev_close) * scale >= 600 * prev_close {
            high_surge_count += 1;
            if (high - price) * scale >= 200 * high {
                surge_fade_count += 1;
            }
        }
    }
    let market_halt = if total_valid >= 20 && high_surge_count >= 10 {
        let up_ratio_bps = up_count * BPS / total_valid;
        let surge_fade_rate_bps = surge_fade_count * BPS / high_surge_count;
        surge_fade_rate_bps >= 6_500 && up_ratio_bps <= 3_500
    } else {
        false
    };

    let (mut held_with_quote, mut dropping_held) = (0, 0);
    for position in books.iter().flat_map(|book| &book.positions) {
        if position.quantity <= 0 {
            continue;
        }
        let Some(quote) = quotes.get(position.symbol.as_str()) else {
            continue;
        };
        if !quote.has_live_price() || quote.prev_close_cents <= 0 {
            continue;
        }
        held_with_quote += 1;
        let price = i128::from(quote.price_cents);
        let prev_close = i128::from(quote.prev_close_cents);
        let avg_cost = i128::from(position.avg_cost_cents);
        if (price - prev_close) * scale <= -200 * prev_close
            || (avg_cost > 0 && (price - avg_cost) * scale <= -200 * avg_cost)
        {
            dropping_held += 1;
        }
    }
    // The audit has one blocked_reason; prefer the market halt when both fire.
    if market_halt {
        Some("market_surge_fade_halt")
    } else if held_with_quote >= 2 && dropping_held * 2 >= held_with_quote {
        Some("portfolio_stampede_halt")
    } else {
        None
    }
}

/// All candidate signals for one round, ordered by symbol then slot. Held
/// symbols without a live quote are explicit no-quote decisions, not zeros
/// silently treated as tradable.
pub fn score_candidates(
    round_id: &str,
    quotes: &[Quote],
    books: &[SlotBook; 2],
    advice: &AiApplication,
) -> Vec<DecisionSignal> {
    let quote_by_symbol = quotes
        .iter()
        .map(|quote| (quote.symbol.as_str(), quote))
        .collect();
    let buy_halt = buy_halt_reason(&quote_by_symbol, books);
    score_candidates_for_research(round_id, &quote_by_symbol, books, advice, 0, false, buy_halt)
}

pub(super) fn score_candidates_for_research(
    round_id: &str,
    quote_by_symbol: &BTreeMap<&str, &Quote>,
    books: &[SlotBook; 2],
    advice: &AiApplication,
    new_entry_delta: i64,
    pause_new_entries: bool,
    buy_halt: Option<&str>,
) -> Vec<DecisionSignal> {
    let mut symbols: BTreeSet<_> = quote_by_symbol.keys().map(|symbol| symbol.to_string()).collect();
    for book in books {
        for position in &book.positions {
            if position.quantity > 0 {
                symbols.insert(position.symbol.clone());
            }
        }
    }

    let ai_active = advice.ai_ok();
    let ai_bias = advice.effective_bias();
    let ai_confidence = advice.effective_confidence();
    let blocked_symbols: BTreeSet<&str> = advice
        .active_blocked_symbols()
        .iter()
        .map(String::as_str)
        .collect();
    let mut signals = Vec::new();

    for symbol in symbols {
        let quote = quote_by_symbol.get(symbol.as_str()).copied();
        // The score may penalize proximity to either limit. The chase gates
        // only measure the room left before the upper limit.
        let limit_up_distance_bps = quote
            .filter(|q| q.has_live_price() && q.prev_close_cents > 0)
            .and_then(|q| {
                checked_bps(
                    (i128::from(q.effective_limit_up()) - i128::from(q.price_cents)).max(0),
                    i128::from(q.prev_close_cents),
                )
            });
        for slot in Slot::ALL {
            let book = books
                .iter()
                .find(|candidate| candidate.slot == slot)
                .expect("both slot books exist");
            let held = book
                .positions
                .iter()
                .find(|position| position.symbol == symbol && position.quantity > 0);
            let evaluated = evaluate_quote(quote, slot, Some(advice), &symbol);
            let (base_entry, exit_threshold) = slot.thresholds();
            let entry_threshold = (base_entry + advice.effective_entry_delta())
                .clamp(exit_threshold + 1, base_entry + MAX_ENTRY_DELTA);
            let threshold = if held.is_some() {
                exit_threshold
            } else {
                (entry_threshold + new_entry_delta).max(exit_threshold + 1)
            };
            let reached_threshold = if held.is_some() {
                evaluated.score <= exit_threshold
            } else {
                evaluated.score >= threshold
            };

            let mut notes = evaluated.factors.notes.clone();
            // "Do not buy this" applies to additions as well as new seats.
            let ai_blocked = blocked_symbols.contains(symbol.as_str());
            let mut risk_exit = false;
            let mut side = if held.is_some() {
                if let (Some(quote), Some(position)) = (quote, held)
                    && quote.has_live_price()
                    && position.avg_cost_cents > 0
                {
                    let pnl_bps = checked_bps(
                        quote.price_cents as i128 - position.avg_cost_cents as i128,
                        position.avg_cost_cents as i128,
                    )
                    .unwrap_or(0);
                    let (stop_loss, take_profit) = slot.exit_bands();
                    // Keep one-price boards and stocks back at their published
                    // ceiling out of hard take-profit, but not out of stop-loss.
                    let sealed_limit_up = !quote.can_buy()
                        || quote
                            .limit_up_cents
                            .is_some_and(|limit| limit > 0 && quote.price_cents >= limit);
                    if pnl_bps <= stop_loss || (pnl_bps >= take_profit && !sealed_limit_up) {
                        risk_exit = true;
                        notes.push("stop_or_take_profit".into());
                    }
                    // Trailing stop: give back a measured share of the peak gain
                    // and the holding exits regardless of its score. The peak is
                    // updated by the caller after the round commits; here it is
                    // only read. `None` (a holding never yet marked, e.g. right
                    // after a migration) means "start from the current price" --
                    // the same state a fresh buy begins in.
                    let peak = position.peak_price_cents.unwrap_or(quote.price_cents);
                    let peak_gain = peak.saturating_sub(position.avg_cost_cents);
                    if peak_gain > 0
                        && (peak - position.avg_cost_cents) * BPS / position.avg_cost_cents
                            >= TRAILING_ACTIVATION_BPS
                    {
                        let floor = position.avg_cost_cents
                            + peak_gain * (BPS - TRAILING_GIVEUP_BPS) / BPS;
                        if quote.price_cents <= floor && pnl_bps > 0 {
                            risk_exit = true;
                            notes.push("trailing_stop".into());
                        }
                    }
                }
                if risk_exit || reached_threshold {
                    "sell".to_string()
                } else if !ai_blocked && evaluated.score >= entry_threshold {
                    // A held name that still clears the entry bar is a top-up,
                    // not a new seat. Order sizing and the per-symbol ceiling
                    // stay in `execute_signals`, so this cannot exceed them.
                    notes.push("scale_in".into());
                    "buy".to_string()
                } else {
                    "hold".to_string()
                }
            } else if reached_threshold && !ai_blocked {
                "buy".to_string()
            } else {
                "hold".to_string()
            };

            let mut ai_applied = ai_active
                && (advice.effective_bias() != 0
                    || advice.effective_entry_delta() != 0
                    || advice.effective_weight_tilt_bps() != 0
                    || !advice.active_blocked_symbols().is_empty()
                    || !advice.active_suggestions().is_empty());
            let matched_suggestion = advice
                .active_suggestions()
                .iter()
                .find(|item| {
                    item.symbol == symbol
                        && matches!(item.side.as_str(), "buy" | "sell" | "block" | "avoid")
                        && item.matches_slot(slot)
                });
            let suggestion_side = matched_suggestion.map(|item| item.side.as_str());
            let mom_prev = evaluated.factors.momentum_prev_close_bps.unwrap_or(0);
            let mom_open = evaluated.factors.momentum_open_bps.unwrap_or(0);
            let upper_wick = evaluated.factors.kbar_upper_wick_bps.unwrap_or(0);
            let vwap_distance_bps = evaluated.factors.vwap_distance_bps;
            if let Some(vwap_bps) = vwap_distance_bps
                && vwap_bps <= -150
                && mom_prev >= 300
            {
                notes.push("vwap_breakdown_trap".into());
            }
            let chase_or_bull_trap = (mom_prev >= 650 && (mom_open <= -50 || upper_wick >= 150))
                || (slot == Slot::Steady
                    && mom_prev >= 600
                    && limit_up_distance_bps.is_some_and(|distance| distance <= 180))
                || (mom_prev >= 350 && vwap_distance_bps.is_some_and(|v| v <= -180) && mom_open <= -50);
            if ai_active {
                // The model sometimes names a symbol it only read in the market
                // table. A sale of something not held cannot execute; record it
                // instead of letting the audit imply an order was placed.
                if held.is_none() && suggestion_side == Some("sell") {
                    notes.push("ai_sell_without_position".into());
                }
                if held.is_some() && suggestion_side == Some("sell") {
                    side = "sell".into();
                    notes.push("ai_force_sell".into());
                    ai_applied = true;
                } else if !ai_blocked
                    && suggestion_side == Some("buy")
                    && (held.is_none() || advice.is_deep())
                {
                    if risk_exit {
                        notes.push("ai_buy_ignored_risk_exit".into());
                    } else if buy_halt.is_some() && side == "sell" {
                        // A blocked AI add-on must not erase a rule-driven exit.
                        notes.push("ai_buy_ignored_score_exit".into());
                    } else if chase_or_bull_trap {
                        notes.push("ai_chase_guarded".into());
                    } else {
                        if held.is_some() && side != "buy" {
                            notes.push("scale_in".into());
                        }
                        side = "buy".into();
                        notes.push("ai_force_buy".into());
                        ai_applied = true;
                    }
                }
                if let Some(reason_note) = matched_suggestion.and_then(|s| s.reason.as_deref()) {
                    notes.push(format!("ai_reason:{reason_note}"));
                }
            }

            let mut blocked_reason = match quote {
                None => Some("no_live_quote".into()),
                Some(item) if !item.has_live_price() => {
                    notes.push("prev_close_never_used_as_price".into());
                    Some("no_live_price".into())
                }
                Some(item) => item
                    .validate()
                    .err()
                    .map(|error| format!("invalid_quote:{error}")),
            };
            if blocked_reason.is_none() {
                if let Some(reason) = buy_halt.filter(|_| side == "buy") {
                    blocked_reason = Some(reason.into());
                } else if held.is_some() && quote.is_some_and(|item| !item.can_sell()) {
                    blocked_reason = Some("limit_down_sealed".into());
                } else if held.is_none() && quote.is_some_and(|item| !item.can_buy()) {
                    blocked_reason = Some("limit_up_sealed".into());
                } else if held.is_none()
                    && ai_active
                    && (ai_blocked || matches!(suggestion_side, Some("block" | "avoid")))
                {
                    blocked_reason = Some("ai_blocked".into());
                    ai_applied = true;
                } else if held.is_none()
                    && side == "buy"
                    && (mom_prev >= 650 && mom_open <= -100 && upper_wick >= 180
                        || (mom_prev >= 450 && vwap_distance_bps.is_some_and(|v| v <= -220) && mom_open <= -80))
                {
                    blocked_reason = Some("bull_trap_divergence".into());
                } else if held.is_none() && side == "buy" && mom_prev >= ENTRY_CHASE_GAIN_BPS {
                    // Already up past the point where the measured book turned
                    // loss-making on average (4%). See `ENTRY_CHASE_GAIN_BPS`.
                    blocked_reason = Some("entry_chase_gain".into());
                } else if held.is_none()
                    && side == "buy"
                    && limit_up_distance_bps
                        .is_some_and(|distance| distance <= ENTRY_CHASE_LIMIT_DISTANCE_BPS)
                {
                    // Parked near the ceiling: a few percent of upside before the
                    // name can no longer be bought, a full limit-down of downside.
                    // See `ENTRY_CHASE_LIMIT_DISTANCE_BPS`.
                    blocked_reason = Some("entry_chase_limit".into());
                }
            }
            let deep_force_buy = advice.is_deep() && suggestion_side == Some("buy");
            if blocked_reason.is_none()
                && held.is_none()
                && side == "buy"
                && !deep_force_buy
                && (pause_new_entries || (new_entry_delta > 0 && !reached_threshold))
            {
                blocked_reason = Some("research_entry_gate".into());
            }
            if blocked_reason.is_none()
                && side == "buy"
                && quote.is_some_and(|item| is_st_or_delisting_name(item.name.as_deref()))
            {
                blocked_reason = Some("st_or_delisting".into());
            }
            if blocked_reason.is_none() {
                match evaluated.factors.main_force_state.as_deref() {
                    Some("distribution") if held.is_none() && side == "buy" => {
                        blocked_reason = Some("main_force_distribution".into());
                    }
                    Some("washout")
                        if held.is_some()
                            && !risk_exit
                            && !reached_threshold
                            && side == "sell"
                            && notes.iter().any(|note| note == "ai_force_sell") =>
                    {
                        blocked_reason = Some("main_force_washout_hold".into());
                    }
                    _ => {}
                }
            }
            if blocked_reason.is_none()
                && side == "buy"
                && let Some(inv) = matched_suggestion
                    .filter(|item| item.side == "buy")
                    .and_then(|item| item.invalidation_price_cents)
                    .filter(|price| *price > 0)
                && quote.is_some_and(|q| q.has_live_price() && q.price_cents <= inv)
            {
                blocked_reason = Some("ai_thesis_invalidated".into());
            }
            if blocked_reason.is_some() {
                side = "hold".into();
            }
            notes.sort();
            notes.dedup();

            signals.push(DecisionSignal {
                round_id: round_id.to_string(),
                slot,
                symbol: symbol.clone(),
                score: evaluated.score,
                threshold,
                reached_threshold,
                side,
                blocked_reason,
                ai_bias,
                ai_confidence,
                ai_applied,
                factors: evaluated.factors,
                note: notes.join("; "),
                risk_exit,
            });
        }
    }
    signals
}

/// Human-readable bounded proposal input, used only for evolution validation.
pub fn proposal_json(profit_bps: i64, drawdown_bps: i64, round_count: usize) -> Value {
    let entry_delta = if profit_bps < -200 {
        5
    } else if profit_bps > 300 {
        -2
    } else {
        0
    };
    let weight_tilt_bps = if drawdown_bps > 300 {
        -200
    } else if profit_bps > 200 {
        100
    } else {
        0
    };
    let max_positions_delta = if round_count >= 8 && profit_bps > 0 {
        1
    } else if profit_bps < -200 {
        -1
    } else {
        0
    };
    let cash_floor_delta_bps = if drawdown_bps > 200 { 200 } else { 0 };
    json!({
        "entry_delta": entry_delta,
        "weight_tilt_bps": weight_tilt_bps,
        "max_positions_delta": max_positions_delta,
        "cash_floor_delta_bps": cash_floor_delta_bps,
        "scope": "proposal_only_not_applied",
        "basis": "persisted_round_equity",
    })
}

pub fn proposal_within_bounds(proposal: &Value) -> bool {
    let entry = proposal.get("entry_delta").and_then(Value::as_i64).unwrap_or(999);
    let tilt = proposal
        .get("weight_tilt_bps")
        .and_then(Value::as_i64)
        .unwrap_or(999);
    let positions = proposal
        .get("max_positions_delta")
        .and_then(Value::as_i64)
        .unwrap_or(999);
    let floor = proposal
        .get("cash_floor_delta_bps")
        .and_then(Value::as_i64)
        .unwrap_or(999);
    (-5..=5).contains(&entry)
        && (-200..=200).contains(&tilt)
        && (-1..=1).contains(&positions)
        && (0..=200).contains(&floor)
        && (entry != 0 || tilt != 0 || positions != 0 || floor != 0)
}

/// An explicit assertion helper for HTTP callers that want a validation error
/// before opening a transaction. Kept here so decision bounds have one owner.
pub fn validate_advice_shape(advice: &Advice) -> IntradayResult<()> {
    if advice.suggestions.len() > MAX_ADVICE_ITEMS * 10
        || advice.blocked_symbols.len() > MAX_BLOCKED_SYMBOLS * 10
    {
        return Err(super::IntradayError::Rules("advice_payload_too_large".into()));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn low_confidence_advice_is_neutral_even_when_values_are_extreme() {
        let advice = Advice {
            confidence: Some(10),
            bias: Some(999),
            entry_delta: Some(-999),
            weight_tilt_bps: Some(99_999),
            blocked_symbols: vec!["600000.SH".into()],
            suggestions: vec![AdviceSuggestion {
                symbol: "600000.SH".into(),
                side: "buy".into(),
                score_delta: Some(999),
                weight_bps: Some(999),
                ..AdviceSuggestion::default()
            }],
            ..Advice::default()
        };
        let applied = apply_ai_advice("r1", Some(advice));
        assert!(!applied.accepted);
        assert_eq!(applied.bias, 0);
        assert_eq!(applied.entry_delta, 0);
        assert_eq!(applied.weight_tilt_bps, 0);
        assert!(applied.blocked_symbols.is_empty());
        assert!(applied.suggestions.is_empty());
        assert!(applied.ai_error.unwrap().contains("below_confidence_floor"));
    }

    #[test]
    fn raw_llm_json_is_bounded_by_rust_without_python_policy() {
        let advice = Advice {
            raw_advice: Some(json!({
                "model": "remote-llm",
                "confidence": 95,
                "bias": 1000,
                "entry_delta": -1000,
                "weight_tilt_bps": 5000,
                "blocked_symbols": (0..MAX_BLOCKED_SYMBOLS + 3)
                    .map(|i| format!("B{i:03}"))
                    .collect::<Vec<_>>(),
                "suggestions": [
                    {"symbol": "600000.SH", "side": "buy", "score_delta": 1000, "weight_bps": 9999}
                ],
                "reason": "transport only"
            })),
            ..Advice::default()
        };
        let applied = apply_ai_advice("r2", Some(advice));
        assert!(applied.ai_ok());
        assert_eq!(applied.confidence, 95);
        assert_eq!(applied.bias, MAX_AI_BIAS);
        assert_eq!(applied.entry_delta, -MAX_ENTRY_DELTA);
        assert_eq!(applied.weight_tilt_bps, MAX_WEIGHT_TILT_BPS);
        assert_eq!(applied.blocked_symbols.len(), MAX_BLOCKED_SYMBOLS);
        assert_eq!(applied.suggestions[0].score_delta, MAX_SUGGESTION_SCORE_DELTA);
        assert!(applied.clamped_fields.iter().any(|note| note.starts_with("bias:")));
    }

    #[test]
    fn missing_history_uses_only_snapshot_factors() {
        let quote = Quote {
            symbol: "600000.SH".into(),
            name: None,
            price_cents: 1_030,
            prev_close_cents: 1_000,
            open_cents: Some(1_010),
            high_cents: Some(1_040),
            low_cents: Some(1_000),
            limit_up_cents: Some(1_100),
            limit_down_cents: Some(900),
            volume: Some(110_000),
            amount_cents: Some(113_300_000),
            avg_volume: Some(100_000),
            pulse_volume_ratio_bps: None,
            volume_recovery_bps: None,
            trailing_closes: Vec::new(),
            tradable: Some(true),
        };
        let factors = factor_breakdown(&quote);
        assert!(factors.trend_bps.is_none());
        assert!(!factors.used_history);
        assert!(factors.notes.iter().any(|note| note.contains("no_trailing_history")));
        assert!(factors.notes.iter().any(|note| note == "amount_audit_only"));
        assert!(factors.momentum_prev_close_bps.is_some());
        assert!(factors.intraday_position_bps.is_some());
        assert!(factors.kbar_shift_bps.is_some());
    }
}
