//! The sole durable writer for the independent intraday kernel.
//!
//! Every live round uses one SQLite IMMEDIATE transaction: snapshots, all
//! candidate decisions, AI observation, trades, account/position updates,
//! equity point and the round marker commit together. A replayed `round_id`
//! reads its stored outcome and cannot append a second fill.

use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};

use chrono::{DateTime, FixedOffset, NaiveDate, NaiveDateTime, NaiveTime, Timelike};
use rusqlite::{Connection, OpenFlags, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use super::{
    BPS, CreateAccountRequest, MAX_REASON_CHARS, MAX_ROUND_ID_CHARS, MAX_SYMBOL_CHARS,
    MAX_TIME_CHARS, Position, Quote, ResearchEntryPolicy, RunRoundRequest, Slot, SlotBook, apply_buy, apply_sell,
    decision::{AiApplication, DecisionSignal, FillBaseline, SignalBaseline, evaluate_quote,
              proposal_json, proposal_within_bounds},
    fee_cents, labels, split_initial_cash, validate_advice_shape,
    decision::{buy_halt_reason, is_st_or_delisting_name, score_candidates_for_research, vwap_inputs},
};

/// 2,000 yuan keeps the 5-yuan minimum buy commission at or below 0.25%.
pub const MIN_BUY_NOTIONAL_CENTS: i64 = 200_000;
pub const PARTIAL_TP_BPS: i64 = 600;

pub fn probe_entry_budget_cents(
    available: i64,
    is_new_seat: bool,
    main_force_state: Option<&str>,
    full_market_round: bool,
) -> i64 {
    if full_market_round
        && is_new_seat
        && !matches!(main_force_state, Some("accumulation" | "markup"))
    {
        // A marginal increase in available cash must not shrink the probe.
        let probe_floor = MIN_BUY_NOTIONAL_CENTS * 2;
        available.min(probe_floor.max(available / 2))
    } else {
        available
    }
}

#[derive(Debug)]
pub enum IntradayError {
    Database(rusqlite::Error),
    Encoding(serde_json::Error),
    Rules(String),
    NotFound(String),
    Conflict(String),
    Integrity(String),
}

impl From<rusqlite::Error> for IntradayError {
    fn from(error: rusqlite::Error) -> Self {
        Self::Database(error)
    }
}

impl From<serde_json::Error> for IntradayError {
    fn from(error: serde_json::Error) -> Self {
        Self::Encoding(error)
    }
}

impl std::fmt::Display for IntradayError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Database(error) => write!(formatter, "database: {error}"),
            Self::Encoding(error) => write!(formatter, "encoding: {error}"),
            Self::Rules(error) => write!(formatter, "rules: {error}"),
            Self::NotFound(error) => write!(formatter, "not_found: {error}"),
            Self::Conflict(error) => write!(formatter, "conflict: {error}"),
            Self::Integrity(error) => write!(formatter, "integrity: {error}"),
        }
    }
}

impl std::error::Error for IntradayError {}

pub type IntradayResult<T> = Result<T, IntradayError>;

/// Version 2 adds `position.peak_price_cents` for the trailing stop. The
/// migration is additive (nullable column) and re-runnable; see `migrate`.
const INTRADAY_SCHEMA_VERSION: i64 = 2;

/// One fresh account, two slot books and the current equity view.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AccountView {
    pub id: String,
    pub initial_cash_cents: i64,
    pub cash_cents: i64,
    pub created_at: String,
    pub as_of_round_id: Option<String>,
    pub equity_cents: Option<i64>,
    pub profit_cents: Option<i64>,
    #[serde(default)]
    pub daily_pnl_cents: Option<i64>,
    #[serde(default)]
    pub daily_pnl_day: Option<String>,
    pub return_bps: Option<i64>,
    pub slots: Vec<SlotView>,
    pub positions: Vec<Position>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct SlotView {
    pub slot: Slot,
    pub cash_cents: i64,
    pub market_value_cents: Option<i64>,
    pub equity_cents: Option<i64>,
    pub positions: usize,
    pub sellable_positions: usize,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct StoredDecision {
    pub round_id: String,
    pub slot: Slot,
    pub symbol: String,
    #[serde(default)]
    pub name: Option<String>,
    #[serde(default)]
    pub side_label: String,
    #[serde(default)]
    pub blocked_label: String,
    #[serde(default)]
    pub slot_label: String,
    pub score: i64,
    pub threshold: i64,
    pub reached_threshold: bool,
    pub side: String,
    pub blocked_reason: Option<String>,
    pub ai_bias: i64,
    pub ai_confidence: i64,
    pub ai_applied: bool,
    pub factors_json: Value,
    pub note: String,
    pub created_at: String,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct TradeRecord {
    pub id: i64,
    pub round_id: String,
    pub slot: Slot,
    pub symbol: String,
    #[serde(default)]
    pub name: Option<String>,
    #[serde(default)]
    pub side_label: String,
    #[serde(default)]
    pub reason_label: String,
    pub side: String,
    pub quantity: i64,
    pub price_cents: i64,
    pub fee_cents: i64,
    pub reason: String,
    pub ai_applied: bool,
    pub created_at: String,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct RoundSummary {
    pub round_id: String,
    pub started_at: String,
    pub finished_at: String,
    pub quote_count: usize,
    pub trade_count: usize,
    pub ai_ok: bool,
    pub ai_error: Option<String>,
    pub equity_cents: i64,
    pub regime: String,
    #[serde(default)]
    pub regime_label: String,
    #[serde(default)]
    pub ai_label: String,
    /// Original audit note, never rewritten.
    pub note: String,
    #[serde(default)]
    pub note_label: String,
    pub idempotent: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct RoundOutcome {
    pub round: RoundSummary,
    pub decisions: Vec<StoredDecision>,
    pub trades: Vec<TradeRecord>,
    pub account: AccountView,
    pub ai: AiApplication,
}

/// Compact result for transports that only log the size and blocked reasons.
/// The full audit rows are still written; they are just not materialized as
/// `StoredDecision` values or serialized into this response.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct RoundOutcomeSummary {
    pub round: RoundSummary,
    pub decision_count: usize,
    pub blocked_top3: Vec<(String, i64)>,
    pub trades: Vec<TradeRecord>,
    pub account: AccountView,
    pub ai: AiApplication,
}

#[derive(Clone, Copy)]
enum DecisionReadback {
    Full,
    Summary,
}

enum SignalInput<'a> {
    Current,
    Prior(Option<&'a RunRoundRequest>),
}

/// How one round is being run, as opposed to what it is being run on.
///
/// These four travelled to `run_round_tx` as separate arguments (clippy counted
/// nine in all), but they are not independent knobs: a research round decides
/// from the *previous* snapshot, keeps no quote archive of its own, and writes
/// only the summary it needs, while a live round does none of those. Passing
/// them one by one let a caller pick combinations no caller ever wants -- a
/// prior-input round that still archived this round's quotes, a full readback
/// on a ledger it just declined to write.
///
/// They stay as fields rather than collapsing into one enum because two of the
/// four really are orthogonal (`policy` says which entry rule to test,
/// `readback` says how much to return) and an enum over their product would
/// name six variants to express two choices.
struct RoundMode<'a> {
    /// The entry rule under test. `Baseline` for every live round.
    policy: ResearchEntryPolicy,
    /// Which snapshot the decision reads. Carries its own timer: a `Prior`
    /// round's quote archive belongs to the round that provided it.
    input: SignalInput<'a>,
    /// Whether to persist this round's quote archive and per-decision rows.
    /// Derived from `input` today, but stated once here instead of being
    /// re-derived from it at three places inside the round.
    retain_full_audit: bool,
    /// How much of the stored result to return.
    readback: DecisionReadback,
    steady_exit_confirmation: bool,
}

impl<'a> RoundMode<'a> {
    /// The mode a live round uses: current quotes, full audit, full readback.
    fn live() -> Self {
        Self {
            policy: ResearchEntryPolicy::Baseline,
            input: SignalInput::Current,
            retain_full_audit: true,
            readback: DecisionReadback::Full,
            steady_exit_confirmation: false,
        }
    }

    /// The quote list the decision reads, if the mode has one.
    fn signal_quotes<'b>(&'b self, request: &'b RunRoundRequest) -> Option<&'b [Quote]> {
        match &self.input {
            SignalInput::Current => Some(request.quotes.as_slice()),
            SignalInput::Prior(prior) => prior.map(|round| round.quotes.as_slice()),
        }
    }
}

struct RoundExecution {
    round: RoundSummary,
    decisions: Vec<StoredDecision>,
    decision_count: usize,
    blocked_top3: Vec<(String, i64)>,
    trades: Vec<TradeRecord>,
    account: AccountView,
    ai: AiApplication,
}

impl RoundExecution {
    fn into_outcome(self) -> RoundOutcome {
        RoundOutcome {
            round: self.round,
            decisions: self.decisions,
            trades: self.trades,
            account: self.account,
            ai: self.ai,
        }
    }

    fn into_summary(self) -> RoundOutcomeSummary {
        RoundOutcomeSummary {
            round: self.round,
            decision_count: self.decision_count,
            blocked_top3: self.blocked_top3,
            trades: self.trades,
            account: self.account,
            ai: self.ai,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct EquityPoint {
    pub round_id: String,
    pub quote_time: String,
    pub finished_at: String,
    pub equity_cents: i64,
    pub profit_cents: i64,
    pub return_bps: i64,
    pub steady_equity_cents: i64,
    pub aggressive_equity_cents: i64,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct EvolutionPreview {
    pub day: String,
    pub proposal: Value,
    pub before_metrics: Value,
    pub after_metrics: Value,
    pub accepted: bool,
    pub reason: String,
    pub created_at: String,
}

/// One AI observation for the console's AI view. `raw_advice` is the model's
/// verbatim JSON; `clamped_fields` names every value Rust had to bound.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AiObservation {
    pub round_id: String,
    pub started_at: String,
    pub model: String,
    pub raw_advice: String,
    pub accepted: bool,
    pub clamped: bool,
    pub confidence: i64,
    pub reason: String,
    pub clamped_fields: Value,
    pub signal_baseline: Option<SignalBaseline>,
}

/// One trade/decision row inside the per-symbol archive.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct SymbolArchiveEvent {
    pub round_id: String,
    pub started_at: String,
    pub kind: String,
    pub slot: String,
    pub slot_label: String,
    pub side: String,
    pub side_label: String,
    pub quantity: i64,
    pub price_cents: Option<i64>,
    pub score: Option<i64>,
    pub blocked_label: String,
    pub note: String,
}

/// Per-symbol archive: every round that scored the symbol plus every fill.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct SymbolArchive {
    pub symbol: String,
    pub name: Option<String>,
    pub trade_count: usize,
    pub total_pnl_cents: Option<i64>,
    pub buy_quantity: i64,
    pub sell_quantity: i64,
    pub realized_fee_cents: i64,
    pub decision_count: usize,
    pub events: Vec<SymbolArchiveEvent>,
}

/// One risk counter: why decided orders did not fill.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct RiskCounter {
    pub reason: String,
    pub label: String,
    pub count: i64,
}

/// Risk center snapshot: blocked-decision counters over a bounded window.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct RiskSummary {
    pub window_rounds: usize,
    pub blocked_total: i64,
    pub counters: Vec<RiskCounter>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct MainForceSummary {
    pub round_id: Option<String>,
    pub counts: BTreeMap<String, u64>,
    pub holdings: Vec<MainForceHolding>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct MainForceHolding {
    pub slot: String,
    pub symbol: String,
    pub name: Option<String>,
    pub quantity: i64,
    pub main_force_state: Option<String>,
    pub vwap_distance_bps: Option<i64>,
    pub pulse_volume_ratio_bps: Option<i64>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EvolveRequest {
    pub day: String,
    pub created_at: String,
    /// Optional caller-supplied closed-day summary. Missing fields are computed
    /// from persisted rounds for that day; supplied values are audited, not
    /// trusted for policy activation.
    #[serde(default)]
    pub summary: Option<Value>,
    /// A caller cannot turn a proposal on. Built-in validation is the only
    /// accepted gate; even its successful result remains a non-active
    /// proposal until a separate reviewed implementation exists.
    #[serde(default)]
    pub accept: Option<bool>,
}

pub struct IntradayStore {
    pub conn: Connection,
    steady_exit_confirmation: bool,
}

impl IntradayStore {
    /// Open (or create) a separate live database. `PRAGMA user_version` is
    /// checked for legacy V1/V2 files so no old table is migrated in place.
    pub fn open(path: impl AsRef<Path>) -> IntradayResult<Self> {
        if path.as_ref() != Path::new(":memory:")
            && let Some(parent) = path.as_ref().parent()
            && !parent.as_os_str().is_empty()
        {
            std::fs::create_dir_all(parent)
                .map_err(|error| IntradayError::Integrity(error.to_string()))?;
        }
        let conn = Connection::open(path)?;
        conn.pragma_update(None, "journal_mode", "WAL")?;
        conn.pragma_update(None, "foreign_keys", "ON")?;
        conn.pragma_update(None, "busy_timeout", 5_000)?;
        // The default page cache is 2 MB, which is far too small for a round
        // that writes 5 219 quotes and 10 438 decisions every three minutes:
        // every round re-read the same B-tree pages from disk. 64 MB is well
        // inside the server's headroom and removes that churn.
        conn.pragma_update(None, "cache_size", -64_000)?;
        // NORMAL is the WAL-safe setting: a committed transaction survives a
        // process crash and only an OS crash can lose the tail, which for a
        // paper ledger is an acceptable trade for one fewer fsync per round.
        conn.pragma_update(None, "synchronous", "NORMAL")?;
        // Keep the WAL bounded. The default 1000-page auto-checkpoint let a
        // single session reach 35 MB of WAL; 4000 pages (~16 MB) checkpoints
        // often enough to stay small without stalling a round.
        conn.pragma_update(None, "wal_autocheckpoint", 4_000)?;
        // Checkpoints reuse the WAL file but never shrink it unless this limit
        // is set: one backfill left a 255 MB -wal beside the 3.6 GB database,
        // holding that space until the next restart. Cap the file so a
        // checkpoint can hand the pages back to the filesystem.
        conn.pragma_update(None, "journal_size_limit", 64 * 1024 * 1024)?;
        let store = Self { conn, steady_exit_confirmation: false };
        store.migrate()?;
        Ok(store)
    }

    /// Read-only connection to an already initialized intraday database.
    pub fn open_read_only(path: impl AsRef<Path>) -> IntradayResult<Self> {
        let conn = Connection::open_with_flags(
            path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )?;
        let store = Self { conn, steady_exit_confirmation: false };
        // A read-only connection cannot run `migrate()`, so it accepts both the
        // current version and anything older: migrations so far are additive
        // (nullable columns, e.g. the schema-2 peak_price_cents), and old
        // queries keep working over them. What it must never accept is a
        // database from a NEWER schema -- reading that risks silently
        // misinterpreting rows this reader was never built for. Accepting
        // older versions is also what keeps the rollback window open: a reader
        // built for schema 1 still serves the console while a schema-2 writer
        // owns the file.
        let version: i64 = store
            .conn
            .pragma_query_value(None, "user_version", |row| row.get(0))?;
        if version > INTRADAY_SCHEMA_VERSION {
            return Err(IntradayError::Integrity(format!(
                "unsupported_intraday_schema:{version}"
            )));
        }
        Ok(store)
    }

    pub fn with_steady_exit_confirmation(mut self, enabled: bool) -> Self {
        self.steady_exit_confirmation = enabled;
        self
    }

    /// Reclaim unused pages on the writer outside trading hours.
    pub fn compact(&self) -> IntradayResult<()> {
        let checkpoint = || -> IntradayResult<()> {
            let busy: i64 = self.conn.query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |row| {
                row.get(0)
            })?;
            if busy != 0 {
                return Err(IntradayError::Conflict("compaction_checkpoint_busy".into()));
            }
            Ok(())
        };
        checkpoint()?;
        self.conn.execute_batch("VACUUM")?;
        // VACUUM itself writes to the WAL; flush it before returning.
        checkpoint()
    }

    fn migrate(&self) -> IntradayResult<()> {
        let legacy: i64 = self
            .conn
            .pragma_query_value(None, "user_version", |row| row.get(0))?;
        // A file from an OLDER schema is exactly what migrations exist for: the
        // additive steps below bring it up in place. The 2026-12-01 deploy
        // refused a live schema-1 file here and crash-looped the kernel until
        // manual rollback -- the guard must only stop NEWER files, which this
        // binary cannot interpret (the same rule open_read_only applies).
        if legacy > INTRADAY_SCHEMA_VERSION {
            return Err(IntradayError::Integrity(format!(
                "unsupported_intraday_schema:{legacy}; use a matching binary"
            )));
        }
        // A legacy daily database has differently shaped tables with some of
        // the same names. Refuse it before CREATE TABLE or any migration, so
        // opening an old path never reinterprets its rows as live state.
        let legacy_table: Option<String> = self.conn.query_row(
            "SELECT name FROM sqlite_master WHERE type='table' \
             AND name IN ('day_run','slot_equity_day','schema_version','bar') LIMIT 1",
            [],
            |row| row.get(0),
        ).optional()?;
        if let Some(table) = legacy_table {
            return Err(IntradayError::Integrity(format!(
                "daily_schema_detected:{table}; use a fresh ASTOCK_V2_LIVE_DB"
            )));
        }
        self.conn.execute_batch(
            r#"
            CREATE TABLE IF NOT EXISTS intraday_schema(version INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS account(
                id TEXT PRIMARY KEY,
                initial_cash_cents INTEGER NOT NULL,
                cash_cents INTEGER NOT NULL CHECK(cash_cents >= 0),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS slot_book(
                slot TEXT PRIMARY KEY,
                cash_cents INTEGER NOT NULL CHECK(cash_cents >= 0)
            );
            CREATE TABLE IF NOT EXISTS ledger_adjustment(
                incident TEXT NOT NULL,
                symbol TEXT NOT NULL,
                cash_delta_cents INTEGER NOT NULL,
                quantity_delta INTEGER NOT NULL,
                recorded_at TEXT NOT NULL,
                evidence TEXT NOT NULL,
                PRIMARY KEY(incident, symbol),
                CHECK((symbol = '' AND cash_delta_cents <> 0 AND quantity_delta = 0)
                   OR (symbol <> '' AND cash_delta_cents = 0 AND quantity_delta <> 0))
            );
            CREATE TABLE IF NOT EXISTS position(
                slot TEXT NOT NULL,
                symbol TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK(quantity >= 0),
                sellable_quantity INTEGER NOT NULL CHECK(sellable_quantity >= 0),
                avg_cost_cents INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                peak_price_cents INTEGER,
                PRIMARY KEY(slot, symbol),
                CHECK(sellable_quantity <= quantity)
            );
            CREATE TABLE IF NOT EXISTS trade(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                round_id TEXT NOT NULL,
                slot TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                price_cents INTEGER NOT NULL,
                fee_cents INTEGER NOT NULL,
                reason TEXT NOT NULL,
                ai_applied INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(round_id, slot, symbol, side)
            );
            CREATE TABLE IF NOT EXISTS quote_snapshot(
                round_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                name TEXT,
                price_cents INTEGER NOT NULL,
                prev_close_cents INTEGER NOT NULL,
                open_cents INTEGER,
                high_cents INTEGER,
                low_cents INTEGER,
                limit_up_cents INTEGER,
                limit_down_cents INTEGER,
                volume INTEGER,
                amount INTEGER,
                volume_recovery_bps INTEGER,
                quote_time TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY(round_id, symbol)
            );
            CREATE TABLE IF NOT EXISTS decision(
                round_id TEXT NOT NULL,
                slot TEXT NOT NULL,
                symbol TEXT NOT NULL,
                score INTEGER NOT NULL,
                threshold INTEGER NOT NULL,
                reached_threshold INTEGER NOT NULL,
                side TEXT NOT NULL,
                blocked_reason TEXT,
                ai_bias INTEGER NOT NULL,
                ai_confidence INTEGER NOT NULL,
                ai_applied INTEGER NOT NULL,
                factors_json TEXT NOT NULL,
                note TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(round_id, slot, symbol)
            );
            CREATE TABLE IF NOT EXISTS round(
                round_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                quote_count INTEGER NOT NULL,
                trade_count INTEGER NOT NULL,
                ai_ok INTEGER NOT NULL,
                ai_error TEXT,
                equity_cents INTEGER NOT NULL,
                regime TEXT NOT NULL,
                note TEXT NOT NULL,
                account_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ai_observation(
                round_id TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                raw_advice TEXT NOT NULL,
                accepted INTEGER NOT NULL,
                clamped INTEGER NOT NULL,
                confidence INTEGER NOT NULL,
                reason TEXT NOT NULL,
                clamped_fields TEXT NOT NULL,
                application_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS evolution(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                proposal TEXT NOT NULL,
                before_metrics TEXT NOT NULL,
                after_metrics TEXT NOT NULL,
                accepted INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS equity_point(
                round_id TEXT PRIMARY KEY,
                quote_time TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                equity_cents INTEGER NOT NULL,
                profit_cents INTEGER NOT NULL,
                return_bps INTEGER NOT NULL,
                steady_equity_cents INTEGER NOT NULL,
                aggressive_equity_cents INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS trading_day(
                day TEXT PRIMARY KEY,
                rolled_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS decision_by_round ON decision(round_id);
            CREATE INDEX IF NOT EXISTS trade_by_round ON trade(round_id);
            CREATE INDEX IF NOT EXISTS quote_by_round ON quote_snapshot(round_id);
            CREATE INDEX IF NOT EXISTS quote_by_symbol ON quote_snapshot(symbol, round_id);
            -- Account marks need only a held symbol's positive prices and their
            -- timestamps. Cover them so cold reads never fetch full quote pages.
            CREATE INDEX IF NOT EXISTS quote_mark_lookup
                ON quote_snapshot(symbol, round_id, fetched_at, price_cents)
                WHERE price_cents > 0;
            -- The per-symbol archive reads the newest decisions for one symbol.
            -- Without this, that query scans the whole decision table (83万行/天
            -- at 5219 symbols x ~80 rounds) and took 125ms on the first day.
            CREATE INDEX IF NOT EXISTS decision_by_symbol
                ON decision(symbol, round_id);
            -- The risk centre groups blocked decisions over a round window.
            CREATE INDEX IF NOT EXISTS decision_by_blocked
                ON decision(blocked_reason) WHERE blocked_reason IS NOT NULL;
            "#,
        )?;
        // A database created before quote names existed keeps its historical
        // rows NULL. Add the display column only when it is actually missing;
        // re-opening a migrated database is a no-op.
        let quote_columns = {
            let mut statement = self.conn.prepare("PRAGMA table_info(quote_snapshot)")?;
            let names = statement
                .query_map([], |row| row.get::<_, String>(1))?
                .collect::<Result<Vec<_>, _>>()?;
            names
        };
        if !quote_columns.iter().any(|column| column == "name") {
            self.conn
                .execute_batch("ALTER TABLE quote_snapshot ADD COLUMN name TEXT;")?;
        }
        // The implicit rowid after symbol finds the last usable name without
        // reading a symbol's history of blank or placeholder names.
        self.conn.execute_batch(
            "CREATE INDEX IF NOT EXISTS quote_name_lookup ON quote_snapshot(symbol) \
             WHERE name IS NOT NULL AND TRIM(name) <> '' AND TRIM(name) <> '-' \
             AND TRIM(name) <> 'None';",
        )?;
        if !quote_columns.iter().any(|column| column == "volume_recovery_bps") {
            self.conn.execute_batch(
                "ALTER TABLE quote_snapshot ADD COLUMN volume_recovery_bps INTEGER;",
            )?;
        }
        // Schema 2: the trailing stop needs a per-holding peak price. The
        // column is nullable so the migration is additive; a database that has
        // never been marked (or a holding created by an older binary) carries
        // NULL and the round loop treats that as "peak = latest price", which
        // is the same state a fresh buy starts in. Backfilling from the newest
        // snapshot would silently invent a peak from a *later* price than the
        // entry -- backwards-looking but wrong -- so existing holdings start
        // flat and pick up their real peak from the first live round.
        if !has_position_peak(&self.conn)? {
            self.conn.execute_batch(
                "ALTER TABLE position ADD COLUMN peak_price_cents INTEGER;",
            )?;
        }
        let rows: i64 = self.conn.query_row(
            "SELECT count(*) FROM intraday_schema",
            [],
            |row| row.get(0),
        )?;
        if rows == 0 {
            self.conn.execute(
                "INSERT INTO intraday_schema(version) VALUES(?)",
                params![INTRADAY_SCHEMA_VERSION],
            )?;
            self.conn
                .pragma_update(None, "user_version", INTRADAY_SCHEMA_VERSION)?;
        } else {
            let version: i64 = self.conn.query_row(
                "SELECT version FROM intraday_schema LIMIT 1",
                [],
                |row| row.get(0),
            )?;
            if version > INTRADAY_SCHEMA_VERSION {
                return Err(IntradayError::Integrity(format!(
                    "unsupported_intraday_schema:{version}"
                )));
            }
            if version < INTRADAY_SCHEMA_VERSION {
                self.conn.execute(
                    "UPDATE intraday_schema SET version=?",
                    params![INTRADAY_SCHEMA_VERSION],
                )?;
                self.conn
                    .pragma_update(None, "user_version", INTRADAY_SCHEMA_VERSION)?;
            }
        }
        Ok(())
    }

    /// Create the one fresh paper account. This is a deliberately separate
    /// single-row reset from the daily kernel's account creation path.
    pub fn create_account(&mut self, request: &CreateAccountRequest) -> IntradayResult<AccountView> {
        let [steady, aggressive] = split_initial_cash(request.initial_cash_cents)?;
        let created_at = bounded_text(
            request
                .created_at
                .as_deref()
                .unwrap_or("caller_timestamp_required"),
            MAX_TIME_CHARS,
        );
        let transaction = self.conn.transaction_with_behavior(
            rusqlite::TransactionBehavior::Immediate,
        )?;
        let existing: Option<String> = transaction
            .query_row("SELECT id FROM account LIMIT 1", [], |row| row.get(0))
            .optional()?;
        if existing.is_some() {
            return Err(IntradayError::Conflict("account_already_exists".into()));
        }
        // A fresh account is the only supported reset, so it must not inherit
        // anything from the state it replaces. The `account` row alone is the
        // existence check: a reset that deleted only that row (or restored a
        // file without its account) used to leave `position` rows behind, and
        // the next round could sell shares the new cash balance never paid
        // for. Clearing the audit tables too keeps one account's history from
        // bleeding into another's equity curve.
        transaction.execute_batch(
            "DELETE FROM decision; \
             DELETE FROM quote_snapshot; \
             DELETE FROM trade; \
             DELETE FROM ledger_adjustment; \
             DELETE FROM equity_point; \
             DELETE FROM ai_observation; \
             DELETE FROM evolution; \
             DELETE FROM trading_day; \
             DELETE FROM position; \
             DELETE FROM slot_book; \
             DELETE FROM account;",
        )?;
        transaction.execute(
            "INSERT INTO account(id, initial_cash_cents, cash_cents, created_at) VALUES(?,?,?,?)",
            params![
                "live-paper-account",
                request.initial_cash_cents,
                request.initial_cash_cents,
                created_at
            ],
        )?;
        transaction.execute(
            "INSERT INTO slot_book(slot, cash_cents) VALUES('steady', ?), ('aggressive', ?)",
            params![steady, aggressive],
        )?;
        transaction.commit()?;
        self.account_view()
    }

    /// Move yesterday's bought shares into `sellable_quantity`. This is an
    /// explicit caller-owned day boundary, never a wall-clock inference.
    pub fn roll_trading_day(&mut self, day: &str, at: &str) -> IntradayResult<usize> {
        let day = require_bounded(day, "day", MAX_TIME_CHARS)?;
        let at = require_bounded(at, "at", MAX_TIME_CHARS)?;
        let transaction = self.conn.transaction_with_behavior(
            rusqlite::TransactionBehavior::Immediate,
        )?;
        ensure_account(&transaction)?;
        let already: Option<String> = transaction
            .query_row(
                "SELECT day FROM trading_day WHERE day=?",
                params![day],
                |row| row.get(0),
            )
            .optional()?;
        if already.is_some() {
            return Err(IntradayError::Conflict("day_already_rolled".into()));
        }
        let count = transaction.execute(
            "UPDATE position SET sellable_quantity=quantity, updated_at=? WHERE quantity>0",
            params![at],
        )?;
        transaction.execute(
            "INSERT INTO trading_day(day, rolled_at) VALUES(?,?)",
            params![day, at],
        )?;
        transaction.commit()?;
        Ok(count)
    }

    /// Execute exactly one round. Advice is clamped here, then active values
    /// are passed to decision scoring and order sizing. Replays return the
    /// stored result without writing any new quote, decision, trade or equity.
    pub fn run_round(&mut self, request: &RunRoundRequest) -> IntradayResult<RoundOutcome> {
        self.run_in_mode(request, RoundMode::live())
            .map(RoundExecution::into_outcome)
    }

    /// Execute the same round and write the same full audit, but return only
    /// the decision count and blocked-reason top three. An idempotent replay
    /// derives those from the persisted rows, so it works whether the original
    /// request used the full or summary response mode.
    pub fn run_round_summary(
        &mut self,
        request: &RunRoundRequest,
    ) -> IntradayResult<RoundOutcomeSummary> {
        self.run_in_mode(
            request,
            RoundMode {
                readback: DecisionReadback::Summary,
                ..RoundMode::live()
            },
        )
        .map(RoundExecution::into_summary)
    }

    /// Apply an experimental rule only on a non-durable ledger.
    pub fn run_research_round(
        &mut self,
        request: &RunRoundRequest,
        policy: ResearchEntryPolicy,
    ) -> IntradayResult<RoundOutcome> {
        self.validate_research_policy(policy)?;
        self.run_in_mode(
            request,
            RoundMode {
                policy,
                ..RoundMode::live()
            },
        )
        .map(RoundExecution::into_outcome)
    }

    /// Price orders at the next snapshot using only the previous round's
    /// signal inputs. The opening snapshot starts each session without orders.
    pub fn run_forward_research_round(
        &mut self,
        request: &RunRoundRequest,
        prior: Option<&RunRoundRequest>,
        policy: ResearchEntryPolicy,
    ) -> IntradayResult<RoundOutcome> {
        self.validate_research_policy(policy)?;
        if let Some(prior) = prior {
            let clock = |input: &RunRoundRequest| {
                chrono::DateTime::parse_from_rfc3339(&input.quote_time)
                    .map_err(|_| IntradayError::Rules("invalid_research_quote_time".into()))
            };
            let previous = clock(prior)?;
            let current = clock(request)?;
            if current <= previous || prior.quote_time.get(..10) != request.quote_time.get(..10) {
                return Err(IntradayError::Rules("research_requires_later_same_day_execution".into()));
            }
        }
        self.run_in_mode(
            request,
            RoundMode {
                policy,
                input: SignalInput::Prior(prior),
                // A forward round decides from a snapshot another round
                // already archived. Re-archiving it here would silently give
                // the research ledger quotes no live round ever saw.
                retain_full_audit: false,
                ..RoundMode::live()
            },
        )
        .map(RoundExecution::into_outcome)
    }

    fn validate_research_policy(&self, policy: ResearchEntryPolicy) -> IntradayResult<()> {
        if self.conn.path() != Some("") {
            return Err(IntradayError::Rules("research_requires_in_memory_ledger".into()));
        }
        match policy {
            ResearchEntryPolicy::WeakEntryBuffer { points }
            | ResearchEntryPolicy::StrongEntryRelief { points } if !(1..=15).contains(&points) => {
                return Err(IntradayError::Rules("research_entry_points_out_of_range".into()));
            }
            _ => {}
        }
        Ok(())
    }

    fn run_in_mode(
        &mut self,
        request: &RunRoundRequest,
        mut mode: RoundMode<'_>,
    ) -> IntradayResult<RoundExecution> {
        mode.steady_exit_confirmation = self.steady_exit_confirmation;
        validate_round_request(request)?;
        if let Some(outcome) = self.stored_round_execution(&request.round_id, mode.readback)? {
            return Ok(mark_idempotent(outcome));
        }
        let advice = match &mode.input {
            SignalInput::Current => request.advice.clone(),
            SignalInput::Prior(prior) => prior.and_then(|round| round.advice.clone()),
        };
        let ai = super::apply_ai_advice(&request.round_id, advice);
        let transaction = self.conn.transaction_with_behavior(
            rusqlite::TransactionBehavior::Immediate,
        )?;
        // A concurrent POST with the same round_id waits on the writer; after
        // the lock is acquired, recheck rather than relying on a race-free UNIQUE.
        if let Some(outcome) =
            stored_round_execution_tx(&transaction, &request.round_id, mode.readback)?
        {
            transaction.rollback()?;
            return Ok(mark_idempotent(outcome));
        }
        let account = ensure_account(&transaction)?;
        let mut books = read_books(&transaction)?;
        let outcome = run_round_tx(
            &transaction,
            request,
            &ai,
            &account,
            &mut books,
            &mode,
        )?;
        // Trades and any audited historical corrections must reconcile before commit.
        let issues = reconcile_ledger(&transaction)?;
        if !issues.is_empty() {
            let detail = issues
                .iter()
                .map(|issue| {
                    format!(
                        "{}:{} (stored={} rebuilt={})",
                        issue.kind, issue.subject, issue.stored, issue.rebuilt
                    )
                })
                .collect::<Vec<_>>()
                .join(", ");
            transaction.rollback()?;
            return Err(IntradayError::Rules(format!(
                "round_would_corrupt_ledger: {detail}"
            )));
        }
        transaction.commit()?;
        Ok(outcome)
    }

    fn stored_round_execution(
        &self,
        round_id: &str,
        readback: DecisionReadback,
    ) -> IntradayResult<Option<RoundExecution>> {
        let exists: Option<String> = self
            .conn
            .query_row(
                "SELECT round_id FROM round WHERE round_id=?",
                params![round_id],
                |row| row.get(0),
            )
            .optional()?;
        if exists.is_none() {
            return Ok(None);
        }
        let transaction = self.conn.unchecked_transaction()?;
        let outcome = stored_round_execution_tx(&transaction, round_id, readback)?;
        Ok(outcome)
    }

    /// The read model describes the live books, so its identity is the newest
    /// committed round. The AI digest uses this date to tell "today's ledger"
    /// (T+1 blocks every sale) from "yesterday's, rolled at the open"; leaving
    /// it NULL made the model report the ledger date as unknown every round.
    pub fn account_view(&self) -> IntradayResult<AccountView> {
        let latest: Option<String> = self
            .conn
            .query_row(
                "SELECT round_id FROM round ORDER BY rowid DESC LIMIT 1",
                [],
                |row| row.get(0),
            )
            .optional()?;
        self.account_view_as_of(latest.as_deref())
    }

    pub fn account_view_as_of(
        &self,
        as_of_round_id: Option<&str>,
    ) -> IntradayResult<AccountView> {
        let snapshot = self.conn.unchecked_transaction()?;
        let account = ensure_account(&snapshot)?;
        let books = read_books(&snapshot)?;
        // Only the held symbols need a mark. Ranking the whole snapshot archive
        // makes this read grow with every round ever run.
        let held: BTreeSet<String> = books
            .iter()
            .flat_map(|book| book.positions.iter().map(|position| position.symbol.clone()))
            .collect();
        let LatestQuotes { prices, names } = latest_quotes(&snapshot, &held)?;
        let mut view = account_view_from(
            &account,
            &books,
            &prices,
            &names,
            as_of_round_id,
        );
        set_daily_pnl(&snapshot, &mut view)?;
        Ok(view)
    }

    pub fn decisions(&self, round_id: &str) -> IntradayResult<Vec<StoredDecision>> {
        let decisions = read_decisions_tx(&self.conn, round_id)?;
        decorate_decisions(&self.conn, round_id, None, decisions)
    }

    /// Decisions for one round, split into what a reader needs and the bulk.
    ///
    /// One round writes 10 438 rows (5 219 symbols x 2 slots) and only ~2.6%
    /// of them are an order or a blocked order; the rest are plain `hold`.
    /// Shipping all of them cost 9.1 MB and 3.4 s per request, and the console
    /// re-fetched that every 30 seconds. `signals_only` keeps the rows that
    /// carry a decision (any non-`hold` side, or a blocked reason) and reports
    /// the full count separately so the reader still sees "273 / 10 438".
    pub fn decisions_split(
        &self,
        round_id: &str,
        signals_only: bool,
    ) -> IntradayResult<(Vec<StoredDecision>, usize)> {
        let all = read_decisions_tx(&self.conn, round_id)?;
        let total = all.len();
        let kept = if signals_only {
            all.into_iter()
                .filter(|item| item.side != "hold" || item.blocked_reason.is_some())
                .collect()
        } else {
            all
        };
        let decorated = decorate_decisions(&self.conn, round_id, None, kept)?;
        Ok((decorated, total))
    }

    pub fn trades(&self) -> IntradayResult<Vec<TradeRecord>> {
        let mut statement = self.conn.prepare(
            "SELECT id, round_id, slot, symbol, side, quantity, price_cents, fee_cents, \
             reason, ai_applied, created_at FROM trade ORDER BY id DESC LIMIT 1000",
        )?;
        let rows = statement.query_map([], map_trade)?;
        let trades = rows.collect::<Result<Vec<_>, _>>()?;
        decorate_trades(&self.conn, None, trades)
    }

    pub fn rounds(&self) -> IntradayResult<Vec<RoundSummary>> {
        self.rounds_limited(ROUND_LIST_LIMIT)
    }

    /// Newest `limit` rounds, oldest first (the order the console expects).
    ///
    /// `round` is ledger history and is never pruned, so after a year it holds
    /// ~20 000 rows and the console was re-fetching all of them every 30
    /// seconds (10.5 MB per request). The scheduler view and the round picker
    /// only ever look at recent rounds; a bounded window keeps the payload flat
    /// without losing any stored history.
    pub fn rounds_limited(&self, limit: usize) -> IntradayResult<Vec<RoundSummary>> {
        let limit = limit.clamp(1, 5_000) as i64;
        let mut statement = self.conn.prepare(
            "SELECT round_id, started_at, finished_at, quote_count, trade_count, ai_ok, \
             ai_error, equity_cents, regime, note FROM ( \
                 SELECT round_id, started_at, finished_at, quote_count, trade_count, ai_ok, \
                        ai_error, equity_cents, regime, note FROM round \
                 ORDER BY started_at DESC, round_id DESC LIMIT ? \
             ) ORDER BY started_at, round_id",
        )?;
        let rows = statement.query_map(params![limit], map_round)?;
        Ok(rows.collect::<Result<Vec<_>, _>>()?)
    }

    pub fn equity_curve(&self) -> IntradayResult<Vec<EquityPoint>> {
        let mut statement = self.conn.prepare(
            "SELECT round_id, quote_time, finished_at, equity_cents, profit_cents, \
             return_bps, steady_equity_cents, aggressive_equity_cents \
             FROM equity_point ORDER BY rowid",
        )?;
        let rows = statement.query_map([], |row| {
            Ok(EquityPoint {
                round_id: row.get(0)?,
                quote_time: row.get(1)?,
                finished_at: row.get(2)?,
                equity_cents: row.get(3)?,
                profit_cents: row.get(4)?,
                return_bps: row.get(5)?,
                steady_equity_cents: row.get(6)?,
                aggressive_equity_cents: row.get(7)?,
            })
        })?;
        let points = rows.collect::<Result<Vec<_>, _>>()?;
        Ok(downsample_equity(points, EQUITY_CURVE_POINTS))
    }

    /// AI observations, newest first. Bounded window: a full session is ~80
    /// rounds, so 160 covers one day plus carry-over without growing forever.
    pub fn ai_observations(&self, limit: usize) -> IntradayResult<Vec<AiObservation>> {
        let limit = limit.clamp(1, 500);
        let mut statement = self.conn.prepare(
            "SELECT o.round_id, COALESCE(r.started_at, ''), o.model, o.raw_advice, \
             o.accepted, o.clamped, o.confidence, o.reason, o.clamped_fields, o.application_json \
             FROM ai_observation o LEFT JOIN round r ON r.round_id = o.round_id \
             ORDER BY COALESCE(r.started_at, o.round_id) DESC LIMIT ?",
        )?;
        let rows = statement.query_map(params![limit as i64], |row| {
            Ok(AiObservation {
                round_id: row.get(0)?,
                started_at: row.get(1)?,
                model: row.get(2)?,
                raw_advice: row.get(3)?,
                accepted: row.get::<_, i64>(4)? != 0,
                clamped: row.get::<_, i64>(5)? != 0,
                confidence: row.get(6)?,
                reason: row.get(7)?,
                clamped_fields: serde_json::from_str(&row.get::<_, String>(8)?)
                    .unwrap_or(Value::Null),
                signal_baseline: serde_json::from_str::<AiApplication>(&row.get::<_, String>(9)?)
                    .ok()
                    .and_then(|application| application.signal_baseline),
            })
        })?;
        Ok(rows.collect::<Result<Vec<_>, _>>()?)
    }

    /// Per-symbol archive: the symbol's fills and the recent decisions that
    /// mention it, newest first. This is V1's 个股档案, rebuilt on the
    /// intraday ledger's own tables — no cross-ledger join, no fabrication.
    pub fn symbol_archive(&self, symbol: &str, decision_limit: usize) -> IntradayResult<SymbolArchive> {
        let symbol = require_bounded(symbol, "symbol", super::MAX_SYMBOL_CHARS)?;
        let decision_limit = decision_limit.clamp(1, 400);
        // Read trades, positions and quotes at the same point in the ledger.
        let snapshot = self.conn.unchecked_transaction()?;
        let name: Option<String> = snapshot
            .query_row(
                "SELECT name FROM quote_snapshot WHERE symbol=? AND name IS NOT NULL \
                 AND TRIM(name) <> '' AND TRIM(name) <> '-' AND TRIM(name) <> 'None' \
                 ORDER BY rowid DESC LIMIT 1",
                params![symbol],
                |row| row.get::<_, Option<String>>(0),
            )
            .optional()?
            .flatten()
            .and_then(|name| sanitized_name(Some(name.as_str())));

        // Total P&L includes fills outside the 200-row display slice.
        let mut buy_notional_cents = 0i64;
        let mut sell_notional_cents = 0i64;
        let mut total_fee_cents = 0i64;
        let mut total_trades = 0usize;
        {
            let mut statement = snapshot.prepare(
                "SELECT side, quantity, price_cents, fee_cents FROM trade WHERE symbol=?",
            )?;
            let mut rows = statement.query(params![symbol])?;
            while let Some(row) = rows.next()? {
                let side: String = row.get(0)?;
                let quantity: i64 = row.get(1)?;
                let price_cents: i64 = row.get(2)?;
                let fee_cents: i64 = row.get(3)?;
                match side.as_str() {
                    "buy" => buy_notional_cents += quantity * price_cents,
                    "sell" => sell_notional_cents += quantity * price_cents,
                    _ => {}
                }
                total_fee_cents += fee_cents;
                total_trades += 1;
            }
        }
        let (holding_quantity, holding_cost_cents): (i64, i64) = snapshot.query_row(
            "SELECT COALESCE(SUM(quantity), 0), COALESCE(SUM(quantity * avg_cost_cents), 0) \
             FROM position WHERE symbol=? AND quantity > 0",
            params![symbol],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        let holding_mv_cents = if holding_quantity > 0 {
            snapshot
                .query_row(
                    "SELECT price_cents FROM quote_snapshot WHERE symbol=? AND price_cents > 0 \
                     ORDER BY rowid DESC LIMIT 1",
                    params![symbol],
                    |row| row.get::<_, i64>(0),
                )
                .optional()?
                .map_or(holding_cost_cents, |price_cents| {
                    holding_quantity * price_cents
                })
        } else {
            0
        };
        let total_pnl_cents = if total_trades == 0 && holding_quantity == 0 {
            None
        } else {
            Some(sell_notional_cents - buy_notional_cents - total_fee_cents + holding_mv_cents)
        };

        let mut statement = snapshot.prepare(
            "SELECT round_id, slot, side, quantity, price_cents, fee_cents, reason, created_at \
             FROM trade WHERE symbol=? ORDER BY id DESC LIMIT 200",
        )?;
        let trades = statement
            .query_map(params![symbol], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, i64>(3)?,
                    row.get::<_, i64>(4)?,
                    row.get::<_, i64>(5)?,
                    row.get::<_, String>(6)?,
                    row.get::<_, String>(7)?,
                ))
            })?
            .collect::<Result<Vec<_>, _>>()?;

        let mut statement = snapshot.prepare(
            "SELECT d.round_id, d.slot, d.side, d.score, d.blocked_reason, d.note \
             FROM decision d WHERE d.symbol=? ORDER BY d.rowid DESC LIMIT ?",
        )?;
        let decisions = statement
            .query_map(params![symbol, decision_limit as i64], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, i64>(3)?,
                    row.get::<_, Option<String>>(4)?,
                    row.get::<_, String>(5)?,
                ))
            })?
            .collect::<Result<Vec<_>, _>>()?;

        // started_at per round for display; rounds absent from the round table
        // (in-flight replay) keep an empty string rather than a guess.
        let started = |round_id: &str| -> String {
            snapshot
                .query_row(
                    "SELECT started_at FROM round WHERE round_id=?",
                    params![round_id],
                    |row| row.get::<_, String>(0),
                )
                .optional()
                .ok()
                .flatten()
                .unwrap_or_default()
        };

        let mut events: Vec<SymbolArchiveEvent> = Vec::new();
        let mut buy_quantity = 0i64;
        let mut sell_quantity = 0i64;
        let mut realized_fee_cents = 0i64;
        for (round_id, slot, side, quantity, price, fee, reason, _created) in &trades {
            buy_quantity += if side == "buy" { *quantity } else { 0 };
            sell_quantity += if side == "sell" { *quantity } else { 0 };
            realized_fee_cents += fee;
            events.push(SymbolArchiveEvent {
                round_id: round_id.clone(),
                started_at: started(round_id),
                kind: "trade".into(),
                slot: slot.clone(),
                slot_label: labels::slot_label(slot),
                side: side.clone(),
                side_label: labels::decision_side_label(side),
                quantity: *quantity,
                price_cents: Some(*price),
                score: None,
                blocked_label: labels::trade_reason_label(reason),
                note: reason.clone(),
            });
        }
        for (round_id, slot, side, score, blocked, note) in &decisions {
            events.push(SymbolArchiveEvent {
                round_id: round_id.clone(),
                started_at: started(round_id),
                kind: "decision".into(),
                slot: slot.clone(),
                slot_label: labels::slot_label(slot),
                side: side.clone(),
                side_label: labels::decision_side_label(side),
                quantity: 0,
                price_cents: None,
                score: Some(*score),
                blocked_label: labels::blocked_label(blocked.as_deref()),
                note: note.clone(),
            });
        }
        events.sort_by(|left, right| right.started_at.cmp(&left.started_at));

        Ok(SymbolArchive {
            symbol: symbol.to_string(),
            name,
            trade_count: trades.len(),
            total_pnl_cents,
            buy_quantity,
            sell_quantity,
            realized_fee_cents,
            decision_count: decisions.len(),
            events,
        })
    }

    /// Risk center: why decided orders did not fill, over the most recent
    /// rounds. Reads only persisted `blocked_reason` values — the same values
    /// `execute_signals` writes back when a decided order is skipped.
    pub fn risk_summary(&self, round_window: usize) -> IntradayResult<RiskSummary> {
        let window = round_window.clamp(1, 200) as i64;
        let rounds: Vec<String> = {
            let mut statement = self.conn.prepare(
                "SELECT round_id FROM round ORDER BY started_at DESC LIMIT ?",
            )?;
            statement
                .query_map(params![window], |row| row.get::<_, String>(0))?
                .collect::<Result<Vec<_>, _>>()?
        };
        if rounds.is_empty() {
            return Ok(RiskSummary {
                window_rounds: 0,
                blocked_total: 0,
                counters: Vec::new(),
            });
        }
        let placeholders = vec!["?"; rounds.len()].join(",");
        let sql = format!(
            "SELECT blocked_reason, count(*) FROM decision \
             WHERE round_id IN ({placeholders}) AND blocked_reason IS NOT NULL \
             GROUP BY blocked_reason ORDER BY count(*) DESC"
        );
        let mut statement = self.conn.prepare(&sql)?;
        let params_ref: Vec<&dyn rusqlite::ToSql> =
            rounds.iter().map(|item| item as &dyn rusqlite::ToSql).collect();
        let rows = statement
            .query_map(params_ref.as_slice(), |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, i64>(1)?,
                ))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        let counters: Vec<RiskCounter> = rows
            .into_iter()
            .map(|(reason, count)| RiskCounter {
                label: labels::blocked_label(Some(&reason)),
                count,
                reason,
            })
            .collect();
        let blocked_total: i64 = counters.iter().map(|item| item.count).sum();
        Ok(RiskSummary {
            window_rounds: rounds.len(),
            blocked_total,
            counters,
        })
    }

    /// Build a bounded post-close proposal from persisted equity points.
    /// `accepted` remains false unless the built-in verifier re-runs against
    /// the stored evidence; no proposal is applied to live policy here.
    pub fn evolution(&self) -> IntradayResult<Vec<EvolutionPreview>> {
        let mut statement = self.conn.prepare(
            "SELECT day, proposal, before_metrics, after_metrics, accepted, reason, created_at \
             FROM evolution ORDER BY id",
        )?;
        let rows = statement.query_map([], |row| {
            Ok(EvolutionPreview {
                day: row.get(0)?,
                proposal: serde_json::from_str(&row.get::<_, String>(1)?).unwrap_or(Value::Null),
                before_metrics: serde_json::from_str(&row.get::<_, String>(2)?)
                    .unwrap_or(Value::Null),
                after_metrics: serde_json::from_str(&row.get::<_, String>(3)?)
                    .unwrap_or(Value::Null),
                accepted: row.get::<_, i64>(4)? != 0,
                reason: row.get(5)?,
                created_at: row.get(6)?,
            })
        })?;
        Ok(rows.collect::<Result<Vec<_>, _>>()?)
    }

    pub fn evolve(&mut self, request: &EvolveRequest) -> IntradayResult<EvolutionPreview> {
        let day = require_bounded(&request.day, "day", MAX_TIME_CHARS)?;
        let created_at = require_bounded(&request.created_at, "created_at", MAX_TIME_CHARS)?;
        let transaction = self.conn.transaction_with_behavior(
            rusqlite::TransactionBehavior::Immediate,
        )?;
        let account = ensure_account(&transaction)?;
        let mut statement = transaction.prepare(
            "SELECT equity_cents, profit_cents, return_bps FROM equity_point \
             WHERE substr(quote_time,1,10)=? ORDER BY rowid",
        )?;
        let points = statement
            .query_map(params![day], |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, i64>(2)?,
                ))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        drop(statement);
        let (equity, profit, round_count, max_drawdown_bps) = if points.is_empty() {
            let supplied = request.summary.clone().unwrap_or(json!({}));
            let equity = supplied
                .get("equity_cents")
                .and_then(Value::as_i64)
                .unwrap_or(account.initial_cash_cents);
            let profit = supplied
                .get("profit_cents")
                .and_then(Value::as_i64)
                .unwrap_or(0);
            let rounds = supplied
                .get("round_count")
                .and_then(Value::as_i64)
                .unwrap_or(0)
                .max(0) as usize;
            let drawdown = supplied
                .get("max_drawdown_bps")
                .and_then(Value::as_i64)
                .unwrap_or(0)
                .max(0);
            (equity, profit, rounds, drawdown)
        } else {
            let last = points.last().expect("non-empty");
            let mut peak = points[0].0;
            let mut max_drawdown = 0i64;
            for (equity, _, _) in &points {
                peak = peak.max(*equity);
                if peak > 0 {
                    max_drawdown = max_drawdown.max((peak - *equity) * 10_000 / peak);
                }
            }
            (last.0, last.1, points.len(), max_drawdown)
        };
        let profit_bps = profit
            .saturating_mul(10_000)
            .checked_div(account.initial_cash_cents)
            .unwrap_or(0);
        let before_metrics = json!({
            "source": if points.is_empty() { "caller_summary" } else { "persisted_equity_points" },
            "day": day,
            "equity_cents": equity,
            "profit_cents": profit,
            "profit_bps": profit_bps,
            "round_count": round_count,
            "max_drawdown_bps": max_drawdown_bps,
            "initial_cash_cents": account.initial_cash_cents,
        });
        let proposal = proposal_json(profit_bps, max_drawdown_bps, round_count);
        let verified = points.len() >= 3
            && proposal_within_bounds(&proposal)
            && before_metrics["profit_bps"].as_i64() == Some(profit_bps);
        let after_metrics = json!({
            "measured": false,
            "applied": false,
            "reason": "no_forward_test_or_holdout_validation",
        });
        let accepted = false;
        // A verified proposal is still recorded, but stays inert: activation
        // requires an explicit reviewed implementation, so refusing to persist
        // the proposal would only erase the strongest audit evidence.
        let reason = if verified {
            "verified_proposal_requires_explicit_reviewed_activation"
        } else if points.is_empty() {
            "insufficient_persisted_evidence"
        } else {
            "proposal_not_validated; kept_inert"
        };
        transaction.execute(
            "INSERT INTO evolution(day, proposal, before_metrics, after_metrics, accepted, reason, created_at) \
             VALUES(?,?,?,?,?,?,?)",
            params![
                day,
                proposal.to_string(),
                before_metrics.to_string(),
                after_metrics.to_string(),
                accepted as i64,
                reason,
                created_at
            ],
        )?;
        transaction.commit()?;
        Ok(EvolutionPreview {
            day: day.to_string(),
            proposal,
            before_metrics,
            after_metrics,
            accepted,
            reason: reason.into(),
            created_at: created_at.to_string(),
        })
    }

    /// Extract daily closing OHLCV bars from the final trading round of each
    /// recorded day in `quote_snapshot` (or a single `day_filter`).
    pub fn closing_bars_from_snapshots(
        &self,
        day_filter: Option<&str>,
    ) -> IntradayResult<Vec<crate::store::Bar>> {
        let mut round_stmt = self.conn.prepare(
            "SELECT substr(round_id, 1, 10) AS d, MAX(round_id), finished_at \
             FROM round \
             WHERE round_id NOT LIKE '%-close' AND length(round_id) >= 10 \
             GROUP BY d ORDER BY d ASC",
        )?;
        let day_rounds: Vec<(String, String, String)> = round_stmt
            .query_map([], |row| Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
            )))?
            .collect::<Result<Vec<_>, _>>()?;

        let mut snap_stmt = self.conn.prepare(
            "SELECT symbol, COALESCE(name, ''), price_cents, prev_close_cents, \
             COALESCE(open_cents, price_cents), COALESCE(high_cents, price_cents), \
             COALESCE(low_cents, price_cents), COALESCE(volume, 0), COALESCE(amount, 0) \
             FROM quote_snapshot WHERE round_id = ?1 AND price_cents > 0 ORDER BY symbol ASC",
        )?;
        let mut out = Vec::new();
        for (day, round_id, quote_time) in day_rounds {
            if day.len() != 10 || day.as_bytes().get(4) != Some(&b'-') {
                continue;
            }
            // `finished_at` holds the caller's quote time; `started_at` is the
            // fetch stamp and says nothing about when the price was observed.
            if !at_or_after_close(&quote_time) {
                continue; // a mid-session restart is not the closing print
            }
            if let Some(target) = day_filter
                && day != target
            {
                continue;
            }
            let rows = snap_stmt.query_map(params![round_id], |row| {
                let close_cents: i64 = row.get(2)?;
                let prev_close_cents: i64 = row.get(3)?;
                let open_cents: i64 = row.get(4)?;
                let high_cents: i64 = row.get(5)?;
                let low_cents: i64 = row.get(6)?;
                let volume: i64 = row.get(7)?;
                let amount: i64 = row.get(8)?;
                Ok(crate::store::Bar {
                    symbol: row.get(0)?,
                    day: day.clone(),
                    name: row.get(1)?,
                    open_cents: if open_cents > 0 { open_cents } else { close_cents },
                    high_cents: if high_cents > 0 {
                        high_cents.max(close_cents)
                    } else {
                        close_cents
                    },
                    low_cents: if low_cents > 0 {
                        low_cents.min(close_cents)
                    } else {
                        close_cents
                    },
                    close_cents,
                    prev_close_cents: if prev_close_cents > 0 {
                        prev_close_cents
                    } else {
                        close_cents
                    },
                    volume_shares: volume.max(0),
                    amount_cents: amount.max(0),
                    adjust: "none".into(),
                    source: "live".into(),
                    tradable: close_cents > 0,
                })
            })?;
            for bar in rows {
                out.push(bar?);
            }
        }
        Ok(out)
    }

    /// Count each symbol once and show the current holdings' own slot signals.
    pub fn latest_main_force_summary(&self) -> IntradayResult<MainForceSummary> {
        // The round, counts and holdings must come from the same SQLite snapshot.
        let snapshot = self.conn.unchecked_transaction()?;
        let round_id: Option<String> = snapshot
            .query_row(
                "SELECT round_id FROM round WHERE round_id NOT LIKE '%-close' \
                 ORDER BY julianday(started_at) DESC, started_at DESC, round_id DESC LIMIT 1",
                [],
                |row| row.get(0),
            )
            .optional()?;
        let Some(round_id) = round_id else {
            return Ok(MainForceSummary::default());
        };

        let mut counts = ["accumulation", "markup", "washout", "distribution", "neutral"]
            .into_iter()
            .map(|state| (state.to_owned(), 0))
            .collect::<BTreeMap<_, u64>>();
        // Prefer a measured state over an inert {} row, then prefer steady
        // if both slots have a state. Count each symbol once.
        let mut statement = snapshot.prepare(
            "WITH states AS (
                SELECT symbol, slot, NULLIF(TRIM(json_extract(factors_json, '$.main_force_state')), '') AS state
                FROM decision WHERE round_id = ?1
             ), ranked AS (
                SELECT state, ROW_NUMBER() OVER (
                    PARTITION BY symbol ORDER BY state IS NOT NULL DESC, slot = 'steady' DESC, slot
                ) AS rank
                FROM states
             )
             SELECT state, COUNT(*) FROM ranked WHERE rank = 1 GROUP BY state",
        )?;
        for row in statement.query_map([&round_id], |row| {
            Ok((row.get::<_, Option<String>>(0)?, row.get::<_, u64>(1)?))
        })? {
            let (state, count) = row?;
            let state = state
                .filter(|state| counts.contains_key(state))
                .unwrap_or_else(|| "neutral".to_owned());
            *counts.entry(state).or_default() += count;
        }

        let mut statement = snapshot.prepare(
            "SELECT p.slot, p.symbol, q.name, p.quantity,
                    CASE WHEN d.factors_json IS NOT NULL THEN
                        COALESCE(json_extract(d.factors_json, '$.main_force_state'), 'neutral')
                    END,
                    json_extract(d.factors_json, '$.vwap_distance_bps'),
                    json_extract(d.factors_json, '$.pulse_volume_ratio_bps')
             FROM position p
             LEFT JOIN decision d ON d.round_id = ?1 AND d.slot = p.slot AND d.symbol = p.symbol
             LEFT JOIN quote_snapshot q ON q.round_id = ?1 AND q.symbol = p.symbol
             WHERE p.quantity > 0 ORDER BY p.slot, p.symbol",
        )?;
        let holdings = statement
            .query_map([&round_id], |row| {
                Ok(MainForceHolding {
                    slot: row.get(0)?,
                    symbol: row.get(1)?,
                    name: row.get(2)?,
                    quantity: row.get(3)?,
                    main_force_state: row.get(4)?,
                    vwap_distance_bps: row.get(5)?,
                    pulse_volume_ratio_bps: row.get(6)?,
                })
            })?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(MainForceSummary {
            round_id: Some(round_id),
            counts,
            holdings,
        })
    }

    /// Compute real-time cross-sectional market sentiment from the newest round's snapshot.
    pub fn latest_sentiment(&self) -> IntradayResult<super::MarketSentiment> {
        let latest: Option<(String, String)> = self
            .conn
            .query_row(
                "SELECT round_id, started_at FROM round \
                 WHERE round_id NOT LIKE '%-close' \
                 ORDER BY round_id DESC LIMIT 1",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        let Some((round_id, quote_time)) = latest else {
            return Ok(super::compute_market_sentiment(&[], None, None));
        };
        let mut stmt = self.conn.prepare(
            "SELECT symbol, name, price_cents, prev_close_cents, open_cents, high_cents, \
             low_cents, limit_up_cents, limit_down_cents, volume, amount \
             FROM quote_snapshot WHERE round_id = ?1",
        )?;
        let rows = stmt.query_map(params![round_id], |row| {
            Ok(Quote {
                symbol: row.get(0)?,
                name: row.get(1)?,
                price_cents: row.get(2)?,
                prev_close_cents: row.get(3)?,
                open_cents: row.get(4)?,
                high_cents: row.get(5)?,
                low_cents: row.get(6)?,
                limit_up_cents: row.get(7)?,
                limit_down_cents: row.get(8)?,
                volume: row.get(9)?,
                avg_volume: None,
                pulse_volume_ratio_bps: None,
                volume_recovery_bps: None,
                amount_cents: row.get(10)?,
                tradable: Some(true),
                trailing_closes: Vec::new(),
            })
        })?;
        let mut quotes = Vec::new();
        for q in rows {
            quotes.push(q?);
        }
        Ok(super::compute_market_sentiment(
            &quotes,
            Some(round_id),
            Some(quote_time),
        ))
    }
}

fn validate_round_request(request: &RunRoundRequest) -> IntradayResult<()> {
    require_bounded(&request.round_id, "round_id", MAX_ROUND_ID_CHARS)?;
    require_bounded(&request.quote_time, "quote_time", MAX_TIME_CHARS)?;
    if let Some(fetched_at) = request.fetched_at.as_deref() {
        require_bounded(fetched_at, "fetched_at", MAX_TIME_CHARS)?;
    }
    if request.quotes.is_empty() {
        return Err(IntradayError::Rules("empty_quote_universe".into()));
    }
    let mut seen = BTreeSet::new();
    for quote in &request.quotes {
        let _ = require_bounded(&quote.symbol, "symbol", MAX_SYMBOL_CHARS)?;
        if !seen.insert(quote.symbol.as_str()) {
            return Err(IntradayError::Rules(format!(
                "duplicate_quote_symbol:{}",
                quote.symbol
            )));
        }
    }
    if let Some(advice) = &request.advice {
        validate_advice_shape(advice)?;
    }
    Ok(())
}

/// How many trading days of raw quote/decision audit rows to keep. The ledger
/// (round, trade, position, equity_point, evolution) is never pruned; this only
/// bounds the two high-volume archives that exist for investigation.
pub const AUDIT_RETENTION_DAYS: i64 = 10;

/// Rounds returned by the console's round list.
///
/// The scheduler view and the round picker read recent rounds only. A full
/// session is ~80 rounds, so 600 is roughly a week — enough to see yesterday
/// without shipping years of ledger history on every 30-second refresh.
pub const ROUND_LIST_LIMIT: usize = 600;

/// One way the stored ledger can disagree with itself.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct LedgerInconsistency {
    /// Stable machine name, e.g. `cash_mismatch` or `position_mismatch`.
    pub kind: String,
    /// What the stored row says.
    pub stored: i64,
    /// What replaying the trade rows says it should be.
    pub rebuilt: i64,
    /// The row this concerns: a slot name, a symbol, or empty.
    pub subject: String,
}

impl IntradayStore {
    /// Replay the ledger and report every place it disagrees with itself.
    ///
    /// Cash and positions are stored alongside the trades that produced them,
    /// so a bug in one write path shows up as a permanent, silent drift rather
    /// than an error: the live book carried ~620 CNY of unexplained cash for
    /// days because a reset deleted the trades but not their effect. Nothing
    /// reconciled that, because nothing was checking.
    ///
    /// Read-only on purpose: this reports, it never repairs. A drift has a
    /// cause, and rewriting the balance would hide it.
    pub fn reconcile(&self) -> IntradayResult<Vec<LedgerInconsistency>> {
        reconcile_ledger(&self.conn)
    }

}

/// Replay the ledger against whatever connection or transaction is handed in.
///
/// A free function, not a method: the commit path needs to run this while the
/// connection is already mutably borrowed by an open transaction, and asking
/// `&self` there does not compile. A round must be able to ask "would these
/// writes leave the book consistent?" *before* it commits, and that question
/// can only be asked through the transaction holding the uncommitted fills.
fn reconcile_ledger(conn: &impl ConnLike) -> IntradayResult<Vec<LedgerInconsistency>> {
    let mut out = Vec::new();
        let account = ensure_account(conn)?;
        // Every fill, not `trades()`: that one is deliberately capped at the
        // newest 1 000 for the console, and a reconcile over a truncated ledger
        // would report a phantom drift.
        let mut statement = conn.prepare(
            "SELECT symbol, side, quantity, price_cents, fee_cents FROM trade \
             WHERE reason NOT LIKE 'void:%' ORDER BY id",
        )?;
        let fills = statement
            .query_map([], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, i64>(2)?,
                    row.get::<_, i64>(3)?,
                    row.get::<_, i64>(4)?,
                ))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        // Cash: start from the initial balance and replay every fill. Buys cost
        // notional plus fee, sells return notional minus fee.
        // Corrections account for gaps in archived history without inventing fills.
        // Read-only research may still open snapshots made before this table existed.
        let has_adjustments: bool = conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_adjustment')",
            [],
            |row| row.get(0),
        )?;
        let mut cash = account.initial_cash_cents;
        let mut ledger = BTreeMap::<String, i64>::new();
        if has_adjustments {
            let mut statement = conn.prepare(
                "SELECT symbol, cash_delta_cents, quantity_delta FROM ledger_adjustment",
            )?;
            let mut rows = statement.query([])?;
            while let Some(row) = rows.next()? {
                let symbol: String = row.get(0)?;
                let cash_delta: i64 = row.get(1)?;
                let quantity_delta: i64 = row.get(2)?;
                cash = cash.saturating_add(cash_delta);
                if !symbol.is_empty() {
                    let entry = ledger.entry(symbol).or_default();
                    *entry = entry.saturating_add(quantity_delta);
                }
            }
        }
        for (_, side, quantity, price_cents, fee_cents) in &fills {
            let gross = quantity.saturating_mul(*price_cents);
            cash = if side == "buy" {
                cash.saturating_sub(gross).saturating_sub(*fee_cents)
            } else {
                cash.saturating_add(gross).saturating_sub(*fee_cents)
            };
        }
        if cash != account.cash_cents {
            out.push(LedgerInconsistency {
                kind: "cash_mismatch".into(),
                stored: account.cash_cents,
                rebuilt: cash,
                subject: String::new(),
            });
        }
        // The two slot books must add up to the account: they are the same money
        // seen from two places, and a transfer bug would show here first.
        let books = read_books(conn)?;
        let book_total: i64 = books.iter().map(|book| book.cash_cents).sum();
        if book_total != account.cash_cents {
            out.push(LedgerInconsistency {
                kind: "slot_cash_total_mismatch".into(),
                stored: account.cash_cents,
                rebuilt: book_total,
                subject: String::new(),
            });
        }
        // Positions: the held quantity must equal the net of the fills. A symbol
        // can sit in both slot books at once, so the comparison is per symbol
        // across all books -- taking the ledger once per book would report the
        // second book as an orphan.
        for (symbol, side, quantity, _, _) in &fills {
            let entry = ledger.entry(symbol.clone()).or_insert(0);
            *entry = if side == "buy" {
                entry.saturating_add(*quantity)
            } else {
                entry.saturating_sub(*quantity)
            };
        }
        let mut held_by_symbol: BTreeMap<String, i64> = BTreeMap::new();
        for book in &books {
            for position in &book.positions {
                let entry = held_by_symbol.entry(position.symbol.clone()).or_insert(0);
                *entry = entry.saturating_add(position.quantity);
            }
        }
        for (symbol, held) in &held_by_symbol {
            let expected = ledger.get(symbol).copied().unwrap_or(0);
            if expected != *held {
                out.push(LedgerInconsistency {
                    kind: "position_mismatch".into(),
                    stored: *held,
                    rebuilt: expected,
                    subject: symbol.clone(),
                });
            }
        }
        // A symbol the ledger still holds but no book does is a lost position:
        // its cost was paid and nothing can sell it.
        for (symbol, quantity) in &ledger {
            if *quantity != 0 && !held_by_symbol.contains_key(symbol) {
                out.push(LedgerInconsistency {
                    kind: "position_missing".into(),
                    stored: 0,
                    rebuilt: *quantity,
                    subject: symbol.clone(),
                });
            }
        }
    Ok(out)
}

/// Maximum points returned by the equity curve.
///
/// `equity_point` is ledger history and is never pruned. At 80 rounds a day the
/// curve reaches ~20 000 points in a year; the chart cannot resolve more than a
/// few hundred anyway. Beyond this cap the series is downsampled evenly, always
/// keeping the first and last point so the shape and the endpoints stay true.
pub const EQUITY_CURVE_POINTS: usize = 2_000;

/// Bound an equity series to `cap` points by taking evenly spaced samples.
///
/// Order and endpoints are preserved: the first and last point are always
/// kept, so the chart still starts at the initial value and ends at the
/// current one. A series already within the cap is returned untouched, so a
/// short history is never altered.
pub(crate) fn downsample_equity(points: Vec<EquityPoint>, cap: usize) -> Vec<EquityPoint> {
    if points.len() <= cap || cap < 2 {
        return points;
    }
    let last = points.len() - 1;
    let mut out = Vec::with_capacity(cap);
    for index in 0..cap {
        // Even spacing across the whole range, including both endpoints.
        let source = index * last / (cap - 1);
        out.push(points[source].clone());
    }
    out
}

// Keep retention and account valuation in agreement on what "latest" means.
const LATEST_MARK_ORDER: &str = "julianday(COALESCE(r.started_at, q.fetched_at)) DESC, \
    COALESCE(r.started_at, q.fetched_at) DESC, q.round_id DESC, q.rowid DESC";

/// Delete audit archive rows older than the retention window, except the
/// latest valid mark for each currently held symbol.
///
/// The deletions use a day cut-off derived from the trading-day table and
/// run at most once per trading day.
/// The ledger tables are deliberately untouched: deleting a `round` would
/// break `equity_point`'s history and the per-symbol archive.
fn prune_audit_archives(
    transaction: &Transaction<'_>,
    today: &str,
) -> IntradayResult<()> {
    let cutoff: Option<String> = transaction
        .query_row(
            "SELECT day FROM trading_day WHERE day<? ORDER BY day DESC LIMIT 1 OFFSET ?",
            params![today, AUDIT_RETENTION_DAYS - 1],
            |row| row.get(0),
        )
        .optional()?;
    let Some(cutoff) = cutoff else {
        // Fewer than AUDIT_RETENTION_DAYS trading days exist; nothing to prune.
        return Ok(());
    };
    // Leave the existing archive cutoff based on the stored round day.
    // The newest positive quote may be older than the cutoff after a long
    // suspension. A rowid join skips held symbols with no valid quote rather
    // than putting NULL in the NOT IN list.
    transaction.execute(
        &format!(
            "DELETE FROM quote_snapshot
             WHERE round_id IN (SELECT round_id FROM round WHERE substr(started_at,1,10) < ?)
               AND rowid NOT IN (
                 SELECT mark.rowid
                 FROM (SELECT DISTINCT symbol FROM position WHERE quantity > 0) AS held
                 JOIN quote_snapshot AS mark ON mark.rowid = (
                     SELECT q.rowid FROM quote_snapshot q
                     LEFT JOIN round r ON r.round_id = q.round_id
                     WHERE q.symbol = held.symbol AND q.price_cents > 0
                     ORDER BY {LATEST_MARK_ORDER} LIMIT 1
                 )
               )"
        ),
        params![cutoff],
    )?;
    transaction.execute(
        "DELETE FROM decision WHERE round_id IN ( \
             SELECT round_id FROM round WHERE substr(started_at,1,10) < ? )",
        params![cutoff],
    )?;
    transaction.execute(
        "DELETE FROM ai_observation WHERE round_id IN ( \
             SELECT round_id FROM round WHERE substr(started_at,1,10) < ? )",
        params![cutoff],
    )?;
    Ok(())
}

fn store_quote_snapshot(
    transaction: &Transaction<'_>, request: &RunRoundRequest, quote: &Quote, started_at: &str,
) -> IntradayResult<()> {
    transaction.execute(
        "INSERT INTO quote_snapshot(round_id, symbol, name, price_cents, prev_close_cents, \
         open_cents, high_cents, low_cents, limit_up_cents, limit_down_cents, \
         volume, amount, volume_recovery_bps, quote_time, fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        params![
            request.round_id,
            quote.symbol,
            sanitized_name(quote.name.as_deref()),
            if quote.tradable == Some(false) { 0 } else { quote.price_cents },
            quote.prev_close_cents,
            quote.open_cents,
            quote.high_cents,
            quote.low_cents,
            quote.limit_up_cents,
            quote.limit_down_cents,
            quote.volume,
            quote.amount_cents,
            quote.volume_recovery_bps,
            request.quote_time,
            started_at
        ],
    )?;
    Ok(())
}

// Persist only the preceding round's intentions inside its existing snapshot.
// Older snapshots (and rollback binaries) ignore this field; no schema change.
#[derive(Default, serde::Serialize, serde::Deserialize)]
struct ExitIntent {
    sells: BTreeSet<String>,
    rotation: Option<(String, String)>,
    #[serde(default, skip_serializing_if = "BTreeSet::is_empty")]
    aggressive_ai_sells: BTreeSet<String>,
}

const EXIT_INTENT_KEY: &str = "_steady_exit_intent";

fn previous_exit_intent(
    transaction: &Transaction<'_>,
    quote_time: &str,
) -> IntradayResult<ExitIntent> {
    let prior: Option<(String, Option<String>)> = transaction.query_row(
        "SELECT finished_at, json_extract(account_json, '$._steady_exit_intent') \
         FROM round ORDER BY rowid DESC LIMIT 1",
        [],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional()?;
    let Some((prior_time, Some(intent))) = prior else { return Ok(ExitIntent::default()) };
    let same_day = quote_day(quote_time).zip(quote_day(&prior_time))
        .is_some_and(|(a, b)| a == b);
    let gap = chrono::DateTime::parse_from_rfc3339(quote_time).ok()
        .zip(chrono::DateTime::parse_from_rfc3339(&prior_time).ok())
        .map(|(a, b)| (a - b).num_seconds());
    // Don't count repeated snapshots, the lunch break or an overnight gap.
    if !same_day || !gap.is_some_and(|secs| (60..=420).contains(&secs)) {
        return Ok(ExitIntent::default());
    }
    Ok(serde_json::from_str(&intent).unwrap_or_default())
}

fn run_round_tx(
    transaction: &Transaction<'_>,
    request: &RunRoundRequest,
    ai: &AiApplication,
    account: &AccountRow,
    books: &mut [SlotBook; 2],
    mode: &RoundMode<'_>,
) -> IntradayResult<RoundExecution> {
    let RoundMode {
        policy,
        retain_full_audit,
        readback,
        ..
    } = *mode;
    let signal_quotes = mode.signal_quotes(request);
    let started_at = request.fetched_at.as_deref().unwrap_or(&request.quote_time);
    let finished_at = &request.quote_time;
    let created_at = finished_at;

    // T+1 rollover is driven by the caller-supplied quote_time day, never by
    // a wall clock. The first round of a new trading day promotes yesterday's
    // bought shares to sellable; same-day replays of an already-rolled day are
    // a no-op, and this is invisible to idempotent replays (they return the
    // stored outcome before this runs).
    // The day a round belongs to is the Shanghai date of its caller-supplied
    // quote_time, never a prefix of the raw string: "2026-11-23T00:30:00+00:00"
    // and "2026-11-23T08:30:00+08:00" are the same session but different
    // prefixes, and a date prefix that sorts earlier would roll the day
    // backwards and unlock today's buys.
    let round_day = quote_day(&request.quote_time);
    if let Some(day) = &round_day {
        let already: Option<String> = transaction
            .query_row(
                "SELECT day FROM trading_day WHERE day=?",
                params![day],
                |row| row.get(0),
            )
            .optional()?;
        // Rounds must arrive in session order. A late round dated before the
        // newest rolled day cannot roll anything back, and silently accepting
        // it would let an out-of-order caller re-open an earlier day.
        let newest: Option<String> = transaction
            .query_row(
                "SELECT day FROM trading_day ORDER BY day DESC LIMIT 1",
                [],
                |row| row.get(0),
            )
            .optional()?;
        if newest.as_deref().is_some_and(|latest| latest > day.as_str()) {
            return Err(IntradayError::Rules(format!(
                "round_day_out_of_order: {day} is older than the rolled day"
            )));
        }
        // A day that jumps far ahead is worse than one that lags: accepting it
        // promotes every holding to sellable (breaking T+1 for a round), and
        // from then on every real round looks "older than the rolled day" and
        // is refused -- the account stops trading permanently with no way back
        // but hand-editing the table. The kernel has no calendar, so the bound
        // is calendar days, wide enough for the longest exchange holiday
        // (Spring Festival, 9 days) and narrow enough to reject a stray 2027
        // timestamp while it is still cheap to notice.
        const MAX_DAY_JUMP: i64 = 12;
        if let Some(latest) = newest.as_deref()
            && day.as_str() > latest
        {
            let jumped = day
                .parse::<NaiveDate>()
                .ok()
                .zip(latest.parse::<NaiveDate>().ok())
                .is_none_or(|(ahead, behind)| (ahead - behind).num_days() > MAX_DAY_JUMP);
            if jumped {
                return Err(IntradayError::Rules(format!(
                    "round_day_jumps_ahead: {day} is more than {MAX_DAY_JUMP} days past {latest}"
                )));
            }
        }
        if already.is_none() {
            transaction.execute(
                "UPDATE position SET sellable_quantity=quantity, updated_at=? WHERE quantity>0",
                params![started_at],
            )?;
            for book in books.iter_mut() {
                for position in &mut book.positions {
                    if position.quantity > 0 {
                        position.sellable_quantity = position.quantity;
                    }
                }
            }
            transaction.execute(
                "INSERT INTO trading_day(day, rolled_at) VALUES(?,?)",
                params![day, started_at],
            )?;
            // Retention runs exactly once per trading day (here, after the day
            // marker is written), never inside a round's hot path. Without it
            // the archive grows by ~42万 quote rows and ~83万 decision rows a
            // day: 378 MB after one session, ~700 MB/day forever. Rounds,
            // trades, positions, equity points and evolution history are the
            // ledger and are never pruned; only the two audit archives are.
            prune_audit_archives(transaction, day)?;
        }
    }

    if retain_full_audit {
        for quote in &request.quotes {
            store_quote_snapshot(transaction, request, quote, started_at)?;
        }
    }

    let mut quote_by_symbol = BTreeMap::new();
    for quote in &request.quotes {
        quote_by_symbol.insert(quote.symbol.as_str(), quote);
    }
    let missing_marks: BTreeSet<_> = books.iter()
        .flat_map(|book| book.positions.iter())
        .filter(|position| !quote_by_symbol.get(position.symbol.as_str())
            .is_some_and(|quote| quote.has_live_price()))
        .map(|position| position.symbol.clone())
        .collect();
    let mut marks = latest_prices_for(transaction, &missing_marks)?;
    marks.extend(quote_by_symbol.iter()
        .filter(|(_, quote)| quote.has_live_price())
        .map(|(symbol, quote)| (symbol.to_string(), quote.price_cents)));
    let regime = audit_regime(&request.quotes);
    // Use current execution quotes even when a forward replay scores prior quotes.
    // Keep the same pre-trade halt for AI and baseline, including after exits.
    let buy_halt = buy_halt_reason(&quote_by_symbol, books);
    let prior_quote_by_symbol = match &mode.input {
        SignalInput::Prior(Some(prior)) => Some(
            prior.quotes.iter().map(|quote| (quote.symbol.as_str(), quote)).collect(),
        ),
        _ => None,
    };
    let signal_regime = if policy == ResearchEntryPolicy::Baseline {
        None
    } else {
        signal_quotes.map(audit_regime)
    };
    let new_entry_delta = match (signal_regime.as_deref(), policy) {
        (Some("risk_off"), ResearchEntryPolicy::WeakEntryBuffer { points }) => points,
        (Some("risk_on"), ResearchEntryPolicy::StrongEntryRelief { points }) => -points,
        _ => 0,
    };
    let pause_new_entries = signal_regime.as_deref() == Some("risk_off")
        && policy == ResearchEntryPolicy::WeakEntryPause;
    let score = |advice: &AiApplication| {
        signal_quotes
            .map(|_| {
                score_candidates_for_research(
                    &request.round_id,
                    prior_quote_by_symbol.as_ref().unwrap_or(&quote_by_symbol),
                    books,
                    advice,
                    new_entry_delta,
                    pause_new_entries,
                    buy_halt,
                )
            })
            .unwrap_or_default()
    };
    let signals = score(ai);
    // Compare signals on the same inputs, before sizing and execution.
    let baseline = ai.ai_ok().then(|| {
        let neutral = AiApplication::neutral(&request.round_id, "signal_baseline");
        score(&neutral)
    });
    if retain_full_audit {
        let held_symbols: BTreeSet<_> = books.iter()
            .flat_map(|book| book.positions.iter())
            .filter(|position| position.quantity > 0)
            .map(|position| position.symbol.as_str())
            .collect();
        for signal in &signals {
            store_decision(
                transaction,
                signal,
                ai,
                created_at,
                held_symbols.contains(signal.symbol.as_str()),
            )?;
        }
    }

    let context = RoundContext {
        transaction,
        request,
        ai,
        quote_by_symbol: &quote_by_symbol,
        marks: &marks,
        created_at,
    };
    let mut confirmation = mode.steady_exit_confirmation
        .then(|| previous_exit_intent(transaction, finished_at))
        .transpose()?
        .map(|prior| (prior, ExitIntent::default()));
    let trades = execute_signals(&context, &signals, books, confirmation.as_mut())?;
    let mut ai_audit = ai.clone();
    if let Some(baseline) = &baseline {
        let sides: BTreeMap<_, _> = baseline
            .iter()
            .map(|decision| ((decision.slot, decision.symbol.as_str()), decision.side.as_str()))
            .collect();
        ai_audit.signal_baseline = Some(SignalBaseline {
            compared: signals.len(),
            side_changed: signals.iter().filter(|decision| {
                sides[&(decision.slot, decision.symbol.as_str())] != decision.side
            }).count(),
            fills: trades.iter().map(|trade| FillBaseline {
                slot: trade.slot,
                symbol: trade.symbol.clone(),
                side: trade.side.clone(),
                without_ai: sides[&(trade.slot, trade.symbol.as_str())].to_string(),
            }).collect(),
        });
    }
    // Advance the trailing-stop peak for every surviving holding right before
    // the post-trade books are persisted. `marks` carries the newest live price
    // per symbol (quote first, last-known mark for the ones without a quote
    // this round); the peak only ever moves up, a sold holding is already out
    // of the book, and a re-opened one starts a fresh peak at its entry fill.
    for book in books.iter_mut() {
        for position in book.positions.iter_mut() {
            if let Some(mark) = marks.get(&position.symbol) {
                let peak = position
                    .peak_price_cents
                    .unwrap_or(*mark)
                    .max(*mark);
                position.peak_price_cents = Some(peak);
            }
        }
    }
    write_books(transaction, books, created_at)?;

    let (equity_cents, steady_equity, aggressive_equity) =
        value_equity(books, &marks)?;
    let profit_cents = equity_cents - account.initial_cash_cents;
    let return_bps = if account.initial_cash_cents > 0 {
        profit_cents * 10_000 / account.initial_cash_cents
    } else {
        0
    };
    transaction.execute(
        "INSERT INTO equity_point(round_id, quote_time, finished_at, equity_cents, \
         profit_cents, return_bps, steady_equity_cents, aggressive_equity_cents) \
         VALUES(?,?,?,?,?,?,?,?)",
        params![
            request.round_id,
            request.quote_time,
            finished_at,
            equity_cents,
            profit_cents,
            return_bps,
            steady_equity,
            aggressive_equity
        ],
    )?;

    let note = round_note(request, &signals, ai);
    let round_quotes: BTreeMap<String, Option<String>> = quote_by_symbol
        .iter()
        .map(|(symbol, quote)| {
            (
                symbol.to_string(),
                sanitized_name(quote.name.as_deref()),
            )
        })
        .collect();
    // The POST's own account snapshot follows the same name priority as the
    // GET: this round's quote first, then the most recent stored real name.
    let position_symbols: BTreeSet<String> = books
        .iter()
        .flat_map(|book| book.positions.iter().map(|position| position.symbol.clone()))
        .collect();
    if !retain_full_audit {
        // Forward research only needs durable marks for held symbols. The
        // source input already holds the full audit in the session archive.
        for symbol in &position_symbols {
            if let Some(quote) = quote_by_symbol.get(symbol.as_str()) {
                store_quote_snapshot(transaction, request, quote, started_at)?;
            }
        }
    }
    let round_names = resolve_names(
        transaction,
        &request.round_id,
        Some(&round_quotes),
        &position_symbols,
    )?;
    let mut account_view = account_view_from(
        account,
        books,
        &marks,
        &round_names,
        Some(&request.round_id),
    );
    set_daily_pnl(transaction, &mut account_view)?;
    let account_json = if let Some((_, mut current)) = confirmation {
        // A different order may already have removed the position this round.
        current.sells.retain(|symbol| books[slot_index(Slot::Steady)].positions.iter()
            .any(|position| &position.symbol == symbol));
        current.aggressive_ai_sells.retain(|symbol| books[slot_index(Slot::Aggressive)].positions.iter()
            .any(|position| &position.symbol == symbol));
        if current.rotation.as_ref().is_some_and(|(victim, _)| {
            !books[slot_index(Slot::Steady)].positions.iter()
                .any(|position| &position.symbol == victim)
        }) {
            current.rotation = None;
        }
        let mut snapshot = serde_json::to_value(&account_view)?;
        snapshot[EXIT_INTENT_KEY] = serde_json::to_value(current)?;
        serde_json::to_string(&snapshot)?
    } else {
        serde_json::to_string(&account_view)?
    };
    transaction.execute(
        "INSERT INTO round(round_id, started_at, finished_at, quote_count, trade_count, \
         ai_ok, ai_error, equity_cents, regime, note, account_json) \
         VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        params![
            request.round_id,
            started_at,
            finished_at,
            request.quotes.len() as i64,
            trades.len() as i64,
            ai.ai_ok() as i64,
            ai.ai_error,
            equity_cents,
            regime,
            note,
            account_json
        ],
    )?;
    transaction.execute(
        "INSERT INTO ai_observation(round_id, model, raw_advice, accepted, clamped, \
         confidence, reason, clamped_fields, application_json, created_at) \
         VALUES(?,?,?,?,?,?,?,?,?,?)",
        params![
            ai.round_id,
            ai.model,
            ai.raw_advice,
            ai.accepted as i64,
            ai.clamped as i64,
            ai.confidence,
            ai.reason,
            serde_json::to_string(&ai.clamped_fields)?,
            serde_json::to_string(&ai_audit)?,
            created_at
        ],
    )?;

    let DecisionReadbackResult {
        decisions: stored_decisions,
        decision_count,
        blocked_top3,
    } = decisions_for_response(
        transaction,
        &request.round_id,
        Some(&round_quotes),
        readback,
    )?;
    let stored_trades = decorate_trades(
        transaction,
        Some(&round_quotes),
        read_trades_tx(transaction, &request.round_id)?,
    )?;
    Ok(RoundExecution {
        round: RoundSummary {
            round_id: request.round_id.clone(),
            started_at: started_at.to_string(),
            finished_at: finished_at.to_string(),
            quote_count: request.quotes.len(),
            trade_count: stored_trades.len(),
            ai_ok: ai.ai_ok(),
            ai_error: ai.ai_error.clone(),
            equity_cents,
            regime_label: labels::regime_label(&regime),
            regime,
            ai_label: labels::ai_label(ai.ai_ok(), ai.ai_error.as_deref()),
            note: note.clone(),
            note_label: labels::note_label(&note),
            idempotent: false,
        },
        decisions: stored_decisions,
        decision_count,
        blocked_top3,
        trades: stored_trades,
        account: account_view,
        ai: ai_audit,
    })
}

/// The factor payload persisted with one decision.
///
fn store_decision(
    transaction: &Transaction<'_>,
    signal: &DecisionSignal,
    ai: &AiApplication,
    created_at: &str,
    is_held: bool,
) -> IntradayResult<()> {
    // Most rows are inert watches. The score and threshold remain in their
    // own columns; keep full factors wherever there is a decision to audit.
    // Unlike the round-wide ai_applied flag, a matching suggestion is
    // specific to this symbol and slot. AI blocks already have a reason.
    let factors_json = if signal.side == "hold"
        && signal.blocked_reason.is_none()
        && !signal.reached_threshold
        && !is_held
        && !ai.active_suggestions().iter().any(|item| {
            item.symbol == signal.symbol && item.matches_slot(signal.slot)
        })
    {
        "{}".to_string()
    } else {
        serde_json::to_string(&signal.factors)?
    };
    transaction.execute(
        "INSERT INTO decision(round_id, slot, symbol, score, threshold, reached_threshold, \
         side, blocked_reason, ai_bias, ai_confidence, ai_applied, factors_json, note, created_at) \
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        params![
            signal.round_id,
            signal.slot.as_str(),
            signal.symbol,
            signal.score,
            signal.threshold,
            signal.reached_threshold as i64,
            signal.side,
            signal.blocked_reason,
            signal.ai_bias,
            signal.ai_confidence,
            signal.ai_applied as i64,
            factors_json,
            bounded_text(&signal.note, MAX_REASON_CHARS),
            created_at
        ],
    )?;
    Ok(())
}

/// Extra score a challenger must beat the weakest holding by, in score points.
///
/// The numbers below are the honest round trip of an A-share switch: commission
/// 3 bps twice, stamp duty 5 bps on the sell, plus slippage. In score points
/// (roughly 1 point per 100 bps of momentum plus the confirmations) that is
/// ~18 points, rounded up so a marginal reshuffle never pays for itself out of
/// the book. Bigger is safer: the goal is to stop the book freezing, not to
/// churn it.
fn swap_margin_bps(slot: Slot) -> i64 {
    match slot {
        Slot::Steady => 25,
        Slot::Aggressive => 24,
    }
}

/// The holding a challenger should displace, if any.
///
/// Only a holding that can actually be sold today is eligible: T+1 makes the
/// shares bought this session untouchable, so a name bought an hour ago is not
/// a candidate no matter how weak it looks. Among the sellable ones, the
/// weakest eligible holding loses unless it is profitable with a non-negative
/// rule score. Steady stability mode also keeps non-profitable holdings with
/// a non-negative rule score. Rule scores are cached per slot for this round.
///
/// Returns the symbol rather than a `&Position` on purpose: the caller goes on
/// to mutate the same book, and a borrowed position would keep it immutably
/// borrowed.
fn swap_out_candidate(
    context: &RoundContext<'_>,
    book: &SlotBook,
    challenger: &DecisionSignal,
    rule_scores: &mut BTreeMap<String, i64>,
    steady_hold_buffer: bool,
    already_swapped: bool,
) -> Result<String, &'static str> {
    if already_swapped {
        return Err("max_positions");
    }
    let margin = swap_margin_bps(challenger.slot);
    let mut inside_buffer = false;
    let mut winner_protected = false;
    let mut weakest: Option<(String, i64)> = None;
    for position in &book.positions {
        if position.quantity <= 0 {
            continue;
        }
        // T+1: shares acquired today cannot fund a rotation today.
        if position.sellable_quantity < position.quantity {
            continue;
        }
        // A holding that is not priced this round cannot be scored or sold, so
        // it is not a candidate either.
        let Some(quote) = context.quote_by_symbol.get(position.symbol.as_str()).copied() else {
            continue;
        };
        if !quote.can_sell() || !context.marks.contains_key(position.symbol.as_str()) {
            continue;
        }
        // Compare scores with the same AI adjustments on both sides. Use the
        // unadjusted rule score only for the incumbent's protection.
        let held = evaluate_quote(Some(quote), challenger.slot, Some(context.ai), &position.symbol);
        if challenger.score - held.score <= margin {
            continue;
        }
        let profitable = quote.price_cents > position.avg_cost_cents;
        if (profitable || steady_hold_buffer)
            && *rule_scores.entry(position.symbol.clone()).or_insert_with(|| {
                evaluate_quote(Some(quote), challenger.slot, None, &position.symbol).score
            }) >= 0
        {
            if profitable {
                winner_protected = true;
            } else {
                inside_buffer = true;
            }
            continue;
        }
        if weakest.as_ref().is_none_or(|(_, score)| held.score < *score) {
            weakest = Some((position.symbol.clone(), held.score));
        }
    }
    weakest.map(|(symbol, _)| symbol).ok_or(if inside_buffer {
        "steady_rotation_hold_buffer"
    } else if winner_protected {
        "rotation_winner_protected"
    } else {
        "max_positions"
    })
}

/// The immutable facts one round passes to every step that touches it.
///
/// These travelled as five separate arguments through `execute_signals` and
/// `run_round_tx` (clippy counted 8 and 9), which made a call site unreadable and
/// any new fact a change to every signature. They are one thing: the round being
/// executed. `books` stays out because it is the mutable ledger the steps act on.
struct RoundContext<'a> {
    transaction: &'a Transaction<'a>,
    request: &'a RunRoundRequest,
    ai: &'a AiApplication,
    quote_by_symbol: &'a BTreeMap<&'a str, &'a Quote>,
    marks: &'a BTreeMap<String, i64>,
    created_at: &'a str,
}

fn execute_signals(
    context: &RoundContext<'_>,
    signals: &[DecisionSignal],
    books: &mut [SlotBook; 2],
    mut confirmation: Option<&mut (ExitIntent, ExitIntent)>,
) -> IntradayResult<Vec<TradeRecord>> {
    // Destructuring a reference yields references to references; the helpers
    // below want the values, so the loop rebinds them once here.
    let RoundContext { transaction, request, ai, quote_by_symbol, marks, created_at } = context;
    let (transaction, request, ai, quote_by_symbol, marks, created_at) =
        (*transaction, *request, *ai, *quote_by_symbol, *marks, *created_at);
    let mut out = Vec::new();

    // A decided order that produced no fill must leave its reason on the
    // decision row. A silent `continue` would show "卖出/买入" on the console
    // with no trade and no explanation — the exact gap V1's 风控中心 closed.
    let record_skip = |transaction: &Transaction<'_>,
                       signal: &DecisionSignal,
                       reason: &str,
                       notes: &mut Vec<String>| -> IntradayResult<()> {
        notes.push(reason.to_string());
        notes.sort();
        notes.dedup();
        let note = notes.join("; ");
        transaction.execute(
            "UPDATE decision SET blocked_reason=?, note=? \
             WHERE round_id=? AND slot=? AND symbol=?",
            params![
                reason,
                bounded_text(&note, MAX_REASON_CHARS),
                signal.round_id,
                signal.slot.as_str(),
                signal.symbol
            ],
        )?;
        Ok(())
    };

    // Risk exits first: no sale is skipped because a later buy consumed cash,
    // and a T+1 restriction never becomes a negative position.
    let mut sells: Vec<&DecisionSignal> = signals
        .iter()
        .filter(|signal| signal.side == "sell")
        .collect();
    sells.sort_by(|left, right| {
        left.score
            .cmp(&right.score)
            .then_with(|| left.symbol.cmp(&right.symbol))
            .then_with(|| left.slot.cmp(&right.slot))
    });
    for signal in sells {
        let Some(quote) = quote_by_symbol.get(signal.symbol.as_str()).copied() else {
            continue;
        };
        let index = slot_index(signal.slot);
        let Some(position) = books[index]
            .positions
            .iter()
            .find(|item| item.symbol == signal.symbol)
            .cloned()
        else {
            continue;
        };
        let mut notes: Vec<String> = signal.note.split("; ").map(str::to_string).collect();
        let quantity = position.sellable_quantity.min(position.quantity);
        let quantity = quantity / 100 * 100;
        if quantity <= 0 {
            record_skip(transaction, signal, "t_plus_one", &mut notes)?;
            continue;
        }
        if !quote.can_sell() {
            record_skip(transaction, signal, "limit_down_sealed", &mut notes)?;
            continue;
        }
        if !signal.risk_exit
            && let Some((prior, current)) = confirmation.as_deref_mut()
        {
            let pending = match signal.slot {
                Slot::Steady => Some((
                    &prior.sells, &mut current.sells, "steady_sell_wait_confirm",
                )),
                Slot::Aggressive
                    if !signal.reached_threshold && signal.note.contains("ai_force_sell") =>
                {
                    Some((
                        &prior.aggressive_ai_sells,
                        &mut current.aggressive_ai_sells,
                        "aggressive_ai_sell_wait_confirm",
                    ))
                }
                Slot::Aggressive => None,
            };
            if let Some((prior_sells, current_sells, reason)) = pending
                && !prior_sells.contains(&signal.symbol)
            {
                current_sells.insert(signal.symbol.clone());
                record_skip(transaction, signal, reason, &mut notes)?;
                continue;
            }
        }
        let fill_price_cents = simulated_fill_price_cents("sell", quote);
        let notional = quantity * fill_price_cents;
        let fee = fee_cents("sell", notional)?;
        if fee > notional {
            record_skip(transaction, signal, "fee_exceeds_notional", &mut notes)?;
            continue;
        }
        apply_sell(
            &mut books[index],
            &signal.symbol,
            quantity,
            fill_price_cents,
            fee,
            created_at,
        )?;
        let reason = if signal.note.contains("stop_or_take_profit") {
            "stop_or_take_profit"
        } else if signal.note.contains("trailing_stop") {
            "trailing_stop"
        } else if signal.note.contains("ai_force_sell") {
            "ai_force_sell"
        } else {
            "score_exit"
        };
        let ai_applied = signal.ai_applied && ai.ai_ok();
        transaction.execute(
            "INSERT INTO trade(round_id, slot, symbol, side, quantity, price_cents, fee_cents, \
             reason, ai_applied, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            params![
                request.round_id,
                signal.slot.as_str(),
                signal.symbol,
                "sell",
                quantity,
                fill_price_cents,
                fee,
                reason,
                ai_applied as i64,
                created_at
            ],
        )?;
    }

    // A position can be sold at most once per round, including rotations.
    let mut sold_this_round: BTreeSet<(Slot, String)> = read_trades_tx(transaction, &request.round_id)?
        .into_iter()
        .filter(|trade| trade.side == "sell")
        .map(|trade| (trade.slot, trade.symbol))
        .collect();
    for book in books.iter_mut() {
        for position in book.positions.clone() {
            if sold_this_round.contains(&(book.slot, position.symbol.clone()))
                || position.sellable_quantity < 200
                || position.avg_cost_cents <= 0
            {
                continue;
            }
            let Some(quote) = quote_by_symbol.get(position.symbol.as_str()).copied() else {
                continue;
            };
            if !quote.can_sell() || quote.validate().is_err() {
                continue;
            }
            let pnl_bps = (i128::from(quote.price_cents) - i128::from(position.avg_cost_cents))
                * 10_000 / i128::from(position.avg_cost_cents);
            if pnl_bps < i128::from(PARTIAL_TP_BPS)
                || super::decision::factor_breakdown(quote).main_force_state.as_deref() == Some("markup")
            {
                continue;
            }
            let already_trimmed: bool = transaction.query_row(
                "SELECT EXISTS(SELECT 1 FROM trade WHERE slot=?1 AND symbol=?2 \
                 AND reason='partial_take_profit' AND id > COALESCE(\
                 (SELECT MAX(id) FROM trade WHERE slot=?1 AND symbol=?2 AND side='buy'), 0))",
                params![book.slot.as_str(), position.symbol],
                |row| row.get(0),
            )?;
            if already_trimmed {
                continue;
            }
            let half_qty = position.sellable_quantity.min(position.quantity) / 2 / 100 * 100;
            if half_qty < 100 {
                continue;
            }
            let fill_price_cents = simulated_fill_price_cents("sell", quote);
            let notional = half_qty * fill_price_cents;
            let fee = fee_cents("sell", notional)?;
            if fee > notional {
                continue;
            }
            apply_sell(book, &position.symbol, half_qty, fill_price_cents, fee, created_at)?;
            transaction.execute(
                "INSERT INTO trade(round_id, slot, symbol, side, quantity, price_cents, fee_cents, \
                 reason, ai_applied, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                params![request.round_id, book.slot.as_str(), position.symbol, "sell", half_qty,
                    fill_price_cents, fee, "partial_take_profit", 0, created_at],
            )?;
            sold_this_round.insert((book.slot, position.symbol));
        }
    }

    // Buys are ordered by score, then symbol/slot for deterministic ties.
    let full_market_round = request.quotes.len() >= 100;
    let in_open_session = full_market_round
        && shanghai_round_time(request)
            .is_some_and(|time| time.hour() == 9 && (30..45).contains(&time.minute()));
    let mut new_entries_this_round = [0; Slot::ALL.len()];
    let sentiment_max_exposure_bps = if full_market_round {
        super::compute_market_sentiment(&request.quotes, None, None).recommended_max_exposure_bps
    } else {
        10_000
    };
    let is_morning_cooldown = full_market_round && {
        // 09:30~09:41 CST (or 01:30~01:41 UTC) opening impulse window
        let qt = request.quote_time.as_str();
        qt.contains("T09:3")
            || qt.contains(" 09:3")
            || qt.contains("T01:3")
            || qt.contains("T09:40")
            || qt.contains(" 09:40")
            || qt.contains("T01:40")
            || qt.contains("T09:41")
            || qt.contains(" 09:41")
            || qt.contains("T01:41")
    };
    let mut buys: Vec<&DecisionSignal> = signals
        .iter()
        .filter(|signal| signal.side == "buy")
        .collect();
    buys.sort_by(|left, right| {
        right
            .score
            .cmp(&left.score)
            .then_with(|| left.symbol.cmp(&right.symbol))
            .then_with(|| left.slot.cmp(&right.slot))
    });
    // A full slot used to reject every new idea: 38 000 blocked buys in one
    // session and not one AI-named buy ever filled, because the only way to
    // free a seat was a stop-loss or a score-exit. A position cap is meant to
    // bound how many names a slot holds, not to freeze the book, so a stronger
    // candidate now displaces the weakest holding it beats by more than the
    // round trip costs. One swap per slot per round keeps turnover bounded and
    // the cap intact.
    let mut swaps: BTreeSet<Slot> = BTreeSet::new();
    let steady_hold_buffer = confirmation.is_some();
    let mut rotation_rule_scores = Slot::ALL.map(|_| BTreeMap::new());
    for signal in buys {
        let Some(quote) = quote_by_symbol.get(signal.symbol.as_str()).copied() else {
            continue;
        };
        if !quote.can_buy() || quote.validate().is_err() {
            continue;
        }
        let index = slot_index(signal.slot);
        let mut notes: Vec<String> = signal.note.split("; ").map(str::to_string).collect();
        if sold_this_round.contains(&(signal.slot, signal.symbol.clone())) {
            record_skip(transaction, signal, "sold_this_round", &mut notes)?;
            continue;
        }
        // Forward replay can execute a prior signal against a newly renamed stock.
        if is_st_or_delisting_name(quote.name.as_deref()) {
            record_skip(transaction, signal, "st_or_delisting", &mut notes)?;
            continue;
        }
        if is_morning_cooldown && quote.prev_close_cents > 0 {
            let chg_bps = (quote.price_cents - quote.prev_close_cents) * 10_000 / quote.prev_close_cents;
            let fading_open = quote.open_cents.is_some_and(|o| quote.price_cents < o);
            if chg_bps >= 450 || fading_open {
                record_skip(transaction, signal, "morning_cooldown_guard", &mut notes)?;
                continue;
            }
        }
        let is_new_entry = books[index]
            .positions
            .iter()
            .all(|position| position.symbol != signal.symbol);
        if full_market_round && is_new_entry && new_entries_this_round[index] >= 1 {
            record_skip(transaction, signal, "entry_pacing_limit", &mut notes)?;
            continue;
        }
        let deep_target_bps = if ai.is_deep() {
            ai.active_suggestions()
                .iter()
                .find(|item| item.symbol == signal.symbol && item.side == "buy" && item.matches_slot(signal.slot))
                .and_then(|item| item.target_weight_bps)
                .filter(|&w| w > 0)
        } else {
            None
        };
        // The name cap holds whether or not the model named a weight. It used
        // to be skipped whenever `target_weight_bps` was present, so with one
        // seat free a single round bought three names on suggestions carrying
        // weights, and the steady book went from 4 to 7 -- then stayed above
        // five for twelve rounds, with 102 fills taking that path. A weight says
        // how much of one name to hold; it does not say how many names the slot
        // may hold.
        let mut rotation = None;
        if is_new_entry && books[index].positions.len() >= signal.slot.max_positions() {
            match swap_out_candidate(
                context,
                &books[index],
                signal,
                &mut rotation_rule_scores[index],
                signal.slot == Slot::Steady && steady_hold_buffer,
                swaps.contains(&signal.slot),
            ) {
                Ok(victim_symbol) => {
                    if sold_this_round.contains(&(signal.slot, victim_symbol.clone())) {
                        record_skip(transaction, signal, "sold_this_round", &mut notes)?;
                        continue;
                    }
                    let Some(victim_quote) = quote_by_symbol.get(victim_symbol.as_str()).copied()
                    else {
                        record_skip(transaction, signal, "max_positions", &mut notes)?;
                        continue;
                    };
                    let Some(victim_position) = books[index]
                        .positions
                        .iter()
                        .find(|item| item.symbol == victim_symbol)
                        .cloned()
                    else {
                        record_skip(transaction, signal, "max_positions", &mut notes)?;
                        continue;
                    };
                    let quantity = (victim_position.sellable_quantity.min(victim_position.quantity)
                        / 100
                        * 100)
                        .min(victim_position.quantity);
                    if quantity <= 0 || !victim_quote.can_sell() {
                        record_skip(transaction, signal, "max_positions", &mut notes)?;
                        continue;
                    }
                    let sell_price_cents = simulated_fill_price_cents("sell", victim_quote);
                    let notional = quantity * sell_price_cents;
                    let fee = fee_cents("sell", notional)?;
                    if fee > notional {
                        record_skip(transaction, signal, "max_positions", &mut notes)?;
                        continue;
                    }
                    if signal.slot == Slot::Steady
                        && let Some((prior, current)) = confirmation.as_deref_mut()
                    {
                        let pair = (victim_symbol.clone(), signal.symbol.clone());
                        // Only the highest-ranked eligible replacement counts.
                        if current.rotation.is_some() || prior.rotation.as_ref() != Some(&pair) {
                            current.rotation.get_or_insert(pair);
                            record_skip(transaction, signal, "steady_rotation_wait_confirm", &mut notes)?;
                            continue;
                        }
                    }
                    // Size against the proceeds without selling the incumbent
                    // unless the replacement can actually be bought.
                    let mut rotated_book = books[index].clone();
                    apply_sell(
                        &mut rotated_book,
                        &victim_symbol,
                        quantity,
                        sell_price_cents,
                        fee,
                        created_at,
                    )?;
                    rotation = Some((rotated_book, victim_symbol, quantity, sell_price_cents, fee));
                }
                Err(reason) => {
                    record_skip(transaction, signal, reason, &mut notes)?;
                    continue;
                }
            }
        }
        // The reserve blocks growth, not an existing one-for-one replacement.
        if in_open_session
            && is_new_entry
            && rotation.is_none()
            && books[index].positions.len() >= signal.slot.max_positions().saturating_sub(2)
        {
            record_skip(transaction, signal, "open_session_reserve", &mut notes)?;
            continue;
        }
        let buy_book = rotation
            .as_ref()
            .map_or(&books[index], |(book, ..)| book);
        let (single_bps, cash_floor_bps) = signal.slot.risk_bps();
        let slot_equity = slot_equity(buy_book, marks)?;
        let sentiment_cash_floor = if full_market_round {
            let cap_bps = if signal.slot == Slot::Steady {
                sentiment_max_exposure_bps.min(8_500)
            } else {
                sentiment_max_exposure_bps
            };
            slot_equity * (10_000 - cap_bps).max(cash_floor_bps) / 10_000
        } else {
            slot_equity * cash_floor_bps / 10_000
        };
        let current_value = buy_book
            .positions
            .iter()
            .find(|item| item.symbol == signal.symbol)
            .and_then(|position| {
                quote_by_symbol
                    .get(position.symbol.as_str())
                    .map(|quote| position.quantity * quote.price_cents)
            })
            .unwrap_or(0);
        let available = if let Some(target_bps) = deep_target_bps {
            // Deep mode lets the model choose the weight, but the slot's own
            // per-name ceiling still applies. Without this cap a single answer
            // of `target_weight_bps: 10000` put an entire slot into one stock
            // while the console still advertised a 15%/30% single-name limit:
            // the documented risk profile was silently suspended, and the
            // position-count check above is skipped whenever this branch runs.
            let target_bps = target_bps.min(single_bps);
            let target_value = slot_equity * target_bps / 10_000;
            let spendable_cash = if full_market_round {
                (buy_book.cash_cents - sentiment_cash_floor).max(0)
            } else {
                buy_book.cash_cents
            };
            (target_value - current_value).min(spendable_cash)
        } else {
            let single_limit = slot_equity * single_bps / 10_000;
            (single_limit - current_value).min(buy_book.cash_cents - sentiment_cash_floor)
        };
        if available <= 0 {
            record_skip(transaction, signal, "cash_budget", &mut notes)?;
            continue;
        }
        let mut suggestion_weight = ai
            .active_suggestions()
            .iter()
            .filter(|item| item.symbol == signal.symbol)
            .fold(0i64, |sum, item| sum.saturating_add(item.weight_bps))
            .clamp(-2_000, 2_000);
        // A confident bullish bias is a bounded exposure tilt too. It cannot
        // raise the per-symbol cap or spend the cash floor; it only tilts the
        // order within those Rust-owned limits.
        if ai.ai_ok() {
            suggestion_weight = suggestion_weight
                .saturating_add(ai.effective_bias().saturating_mul(10))
                .clamp(-9_000, 2_000);
        }
        let ai_sizing = ai.ai_ok() && suggestion_weight != 0;
        let available = probe_entry_budget_cents(
            available,
            is_new_entry,
            signal.factors.main_force_state.as_deref(),
            full_market_round,
        );
        let fill_price_cents = simulated_fill_price_cents("buy", quote);
        let quantity = plan_buy_quantity(available, fill_price_cents, suggestion_weight)?;
        if quantity <= 0 {
            record_skip(transaction, signal, "lot_too_expensive", &mut notes)?;
            continue;
        }
        let notional = quantity * fill_price_cents;
        if notional < MIN_BUY_NOTIONAL_CENTS {
            record_skip(transaction, signal, "order_below_min_notional", &mut notes)?;
            continue;
        }
        let fee = fee_cents("buy", notional)?;
        if notional + fee > buy_book.cash_cents {
            continue;
        }
        if let Some((rotated_book, victim_symbol, sell_quantity, sell_price_cents, sell_fee)) =
            rotation
        {
            books[index] = rotated_book;
            transaction.execute(
                "INSERT INTO trade(round_id, slot, symbol, side, quantity, price_cents, \
                 fee_cents, reason, ai_applied, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                params![
                    request.round_id,
                    signal.slot.as_str(),
                    victim_symbol,
                    "sell",
                    sell_quantity,
                    sell_price_cents,
                    sell_fee,
                    "rotation",
                    0,
                    created_at
                ],
            )?;
            swaps.insert(signal.slot);
        }
        apply_buy(
            &mut books[index],
            &signal.symbol,
            quantity,
            fill_price_cents,
            fee,
            created_at,
        )?;
        let ai_applied = (signal.ai_applied || ai_sizing) && ai.ai_ok();
        transaction.execute(
            "INSERT INTO trade(round_id, slot, symbol, side, quantity, price_cents, fee_cents, \
             reason, ai_applied, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            params![
                request.round_id,
                signal.slot.as_str(),
                signal.symbol,
                "buy",
                quantity,
                fill_price_cents,
                fee,
                "score_entry",
                ai_applied as i64,
                created_at
            ],
        )?;
        // Only filled new names spend the round's allowance, including swaps.
        if full_market_round && is_new_entry {
            new_entries_this_round[index] += 1;
        }
    }
    out.extend(read_trades_tx(transaction, &request.round_id)?);
    Ok(out)
}

/// Price rapid moves against the order, rounding slippage up to whole cents.
pub(super) fn simulated_fill_price_cents(side: &str, quote: &Quote) -> i64 {
    let price = i128::from(quote.price_cents);
    let prev_close = i128::from(quote.prev_close_cents);
    if price <= 0 || prev_close <= 0 {
        return quote.price_cents;
    }
    let scale = i128::from(BPS);
    let day_move = (price - prev_close) * scale;
    let above_vwap = || {
        vwap_inputs(quote).is_some_and(|(amount, shares)| {
            // VWAP must be within the known session range. A mismatched
            // amount/volume pair must not add slippage to an otherwise calm fill.
            quote.low().is_none_or(|low| amount >= i128::from(low) * shares)
                && quote.high().is_none_or(|high| amount <= i128::from(high) * shares)
                && (price * shares - amount) * scale >= 200 * amount
        })
    };
    let slip_bps = match side {
        "buy" if day_move >= 700 * prev_close => 10,
        "buy" if day_move >= 400 * prev_close || above_vwap() => 5,
        "sell" if day_move <= -700 * prev_close => 10,
        "sell" if day_move <= -400 * prev_close => 5,
        _ => return quote.price_cents,
    };
    let slip_cents = (price * slip_bps + scale - 1) / scale;
    if side == "buy" {
        let cage_ceiling = price + (price * 2 / 100).max(10);
        let limit_up = quote
            .limit_up_cents
            .filter(|&limit| limit > 0)
            .unwrap_or(i64::MAX);
        (price + slip_cents).min(cage_ceiling).min(i128::from(limit_up)) as i64
    } else {
        let cage_floor = (price * 98 / 100).max(1);
        let limit_down = quote.limit_down_cents.filter(|&limit| limit > 0).unwrap_or(1);
        (price - slip_cents).max(cage_floor).max(i128::from(limit_down)) as i64
    }
}

fn plan_buy_quantity(
    available_cents: i64,
    price_cents: i64,
    suggestion_weight_bps: i64,
) -> IntradayResult<i64> {
    if available_cents <= 0 || price_cents <= 0 {
        return Ok(0);
    }
    let tilt = suggestion_weight_bps.clamp(-9_000, 2_000);
    let scaled = available_cents
        .saturating_mul(10_000 + tilt)
        .checked_div(10_000)
        .unwrap_or(0);
    // The margin for commission cannot be found by solving a piecewise fee;
    // step down whole lots until `notional + fee` fits the available cash.
    let lot_cost = price_cents
        .checked_mul(100)
        .ok_or_else(|| IntradayError::Rules("amount_overflow".into()))?;
    let mut lots = (scaled / lot_cost).max(0);
    while lots > 0 {
        let notional = lots
            .checked_mul(lot_cost)
            .ok_or_else(|| IntradayError::Rules("amount_overflow".into()))?;
        let fee = fee_cents("buy", notional)?;
        if notional
            .checked_add(fee)
            .ok_or_else(|| IntradayError::Rules("amount_overflow".into()))?
            <= available_cents
        {
            return Ok(lots * 100);
        }
        lots -= 1;
    }
    Ok(0)
}

fn slot_equity(
    book: &SlotBook,
    marks: &BTreeMap<String, i64>,
) -> IntradayResult<i64> {
    let mut equity = book.cash_cents;
    for position in &book.positions {
        // A held position without a mark is not worth nothing. Skipping it
        // understates equity; the account read model already refuses to state
        // a number it cannot value. Falling back to the last known price for
        // that symbol is the one assumption the ledger already relies on when
        // a name does not quote this round — so use the same price here rather
        // than silently dropping the asset.
        let Some(&price) = marks.get(&position.symbol) else {
            return Err(IntradayError::Rules(format!(
                "missing_mark_for_held_position: {}",
                position.symbol
            )));
        };
        equity = position.quantity.checked_mul(price)
            .and_then(|value| equity.checked_add(value))
            .ok_or_else(|| IntradayError::Rules("amount_overflow".into()))?;
    }
    Ok(equity)
}

fn value_equity(
    books: &[SlotBook; 2],
    marks: &BTreeMap<String, i64>,
) -> IntradayResult<(i64, i64, i64)> {
    let steady = slot_equity(&books[0], marks)?;
    let aggressive = slot_equity(&books[1], marks)?;
    Ok((
        steady
            .checked_add(aggressive)
            .ok_or_else(|| IntradayError::Rules("amount_overflow".into()))?,
        steady,
        aggressive,
    ))
}

fn write_books(
    transaction: &Transaction<'_>,
    books: &[SlotBook; 2],
    created_at: &str,
) -> IntradayResult<()> {
    let mut cash_cents: i64 = 0;
    for book in books {
        if book.cash_cents < 0 {
            return Err(IntradayError::Rules("negative_cash".into()));
        }
        cash_cents = cash_cents
            .checked_add(book.cash_cents)
            .ok_or_else(|| IntradayError::Rules("amount_overflow".into()))?;
        transaction.execute(
            "UPDATE slot_book SET cash_cents=? WHERE slot=?",
            params![book.cash_cents, book.slot.as_str()],
        )?;
        transaction.execute(
            "DELETE FROM position WHERE slot=?",
            params![book.slot.as_str()],
        )?;
        for position in &book.positions {
            if position.quantity <= 0
                || position.sellable_quantity < 0
                || position.sellable_quantity > position.quantity
            {
                return Err(IntradayError::Rules("invalid_position".into()));
            }
            transaction.execute(
                "INSERT INTO position(slot, symbol, quantity, sellable_quantity, \
                 avg_cost_cents, updated_at, peak_price_cents) VALUES(?,?,?,?,?,?,?)",
                params![
                    position.slot.as_str(),
                    position.symbol,
                    position.quantity,
                    position.sellable_quantity,
                    position.avg_cost_cents,
                    position.updated_at,
                    position.peak_price_cents,
                ],
            )?;
        }
    }
    transaction.execute(
        "UPDATE account SET cash_cents=?",
        params![cash_cents],
    )?;
    let _ = created_at;
    Ok(())
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct AccountRow {
    id: String,
    initial_cash_cents: i64,
    cash_cents: i64,
    created_at: String,
}

fn ensure_account(conn: &impl ConnLike) -> IntradayResult<AccountRow> {
    conn.query_row(
        "SELECT id, initial_cash_cents, cash_cents, created_at FROM account LIMIT 1",
        [],
        |row| {
            Ok(AccountRow {
                id: row.get(0)?,
                initial_cash_cents: row.get(1)?,
                cash_cents: row.get(2)?,
                created_at: row.get(3)?,
            })
        },
    )
    .optional()?
    .ok_or_else(|| IntradayError::NotFound("account_not_found".into()))
}

fn has_position_peak(conn: &impl ConnLike) -> IntradayResult<bool> {
    let mut statement = conn.prepare("PRAGMA table_info(position)")?;
    let columns = statement.query_map([], |row| row.get::<_, String>(1))?;
    for column in columns {
        if column? == "peak_price_cents" {
            return Ok(true);
        }
    }
    Ok(false)
}

fn read_books(conn: &impl ConnLike) -> IntradayResult<[SlotBook; 2]> {
    let mut books = [
        SlotBook {
            slot: Slot::Steady,
            cash_cents: 0,
            positions: Vec::new(),
        },
        SlotBook {
            slot: Slot::Aggressive,
            cash_cents: 0,
            positions: Vec::new(),
        },
    ];
    for book in &mut books {
        book.cash_cents = conn
            .query_row(
                "SELECT cash_cents FROM slot_book WHERE slot=?",
                params![book.slot.as_str()],
                |row| row.get(0),
            )
            .optional()?
            .ok_or_else(|| IntradayError::Integrity("missing_slot_book".into()))?;
    }
    // Older read-only files cannot add the nullable schema-2 peak column.
    let peak_column = if has_position_peak(conn)? {
        "peak_price_cents"
    } else {
        "NULL"
    };
    let mut statement = conn.prepare(&format!(
        "SELECT slot, symbol, quantity, sellable_quantity, avg_cost_cents, updated_at, \
         {peak_column} FROM position ORDER BY symbol"
    ))?;
    let rows = statement.query_map([], |row| {
        let slot: String = row.get(0)?;
        Ok(Position {
            slot: Slot::parse(&slot).unwrap_or(Slot::Steady),
            symbol: row.get(1)?,
            name: None,
            quantity: row.get(2)?,
            sellable_quantity: row.get(3)?,
            avg_cost_cents: row.get(4)?,
            updated_at: row.get(5)?,
            peak_price_cents: row.get(6)?,
            // Read models are decorated by account_view_from; the durable
            // position table has no columns for these derived marks.
            last_price_cents: None,
            market_value_cents: None,
        })
    })?;
    for position in rows {
        let position = position?;
        books[slot_index(position.slot)].positions.push(position);
    }
    Ok(books)
}

/// Look up marks only for held symbols. The covering index avoids touching
/// quote rows while we compare a symbol's retained positive prices by round
/// time. A quote with no matching round still uses its own fetched_at.
fn latest_prices_for(
    conn: &impl ConnLike,
    symbols: &BTreeSet<String>,
) -> IntradayResult<BTreeMap<String, i64>> {
    let mut prices = BTreeMap::new();
    if symbols.is_empty() {
        return Ok(prices);
    }
    let mut statement = conn.prepare(&format!(
        "SELECT q.price_cents FROM quote_snapshot q \
         LEFT JOIN round r ON r.round_id = q.round_id \
         WHERE q.symbol = ? AND q.price_cents > 0 \
         ORDER BY {LATEST_MARK_ORDER} LIMIT 1"
    ))?;
    for symbol in symbols {
        if let Some(price) = statement.query_row([symbol], |row| row.get(0)).optional()? {
            prices.insert(symbol.clone(), price);
        }
    }
    Ok(prices)
}

/// Latest mark plus the latest non-empty display name for each held symbol.
/// An old row without a name is left NULL; no name is inferred from a code.
struct LatestQuotes {
    prices: BTreeMap<String, i64>,
    /// `None` when the archive predates the `name` column: names are then
    /// unknown rather than absent, and the caller must not print blank names.
    names: BTreeMap<String, Option<String>>,
}

fn latest_quotes(conn: &impl ConnLike, symbols: &BTreeSet<String>) -> IntradayResult<LatestQuotes> {
    let prices = latest_prices_for(conn, symbols)?;
    let mut names = BTreeMap::new();
    if symbols.is_empty() {
        return Ok(LatestQuotes { prices, names });
    }
    // A read-only connection opened against a database whose `name` column was
    // never added has no names to show; it must still return prices and NULLs.
    let has_name = conn
        .prepare("PRAGMA table_info(quote_snapshot)")?
        .query_map([], |row| row.get::<_, String>(1))?
        .collect::<Result<Vec<_>, _>>()?
        .iter()
        .any(|column| column == "name");
    if !has_name {
        return Ok(LatestQuotes { prices, names });
    }
    let mut statement = conn.prepare(
        "SELECT name FROM quote_snapshot WHERE symbol = ? AND name IS NOT NULL \
         AND TRIM(name) <> '' AND TRIM(name) <> '-' AND TRIM(name) <> 'None' \
         ORDER BY rowid DESC LIMIT 1",
    )?;
    for symbol in symbols {
        let name: Option<String> = statement.query_row([symbol], |row| row.get(0)).optional()?;
        if let Some(name) = name {
            names.insert(symbol.clone(), sanitized_name(Some(&name)));
        }
    }
    Ok(LatestQuotes { prices, names })
}

/// `prices` holds each symbol's newest real quote_snapshot mark (the POST
/// path overlays its own live quotes). Both `Position` derived fields and
/// `SlotView.market_value_cents` come from this one map, so a slot is exactly
/// the sum of its shown positions and never a cost-basis substitute.
fn account_view_from(
    account: &AccountRow,
    books: &[SlotBook; 2],
    prices: &BTreeMap<String, i64>,
    round_names: &BTreeMap<String, Option<String>>,
    as_of_round_id: Option<&str>,
) -> AccountView {
    let mut slots = Vec::new();
    let mut positions = Vec::new();
    let mut cash_cents: i64 = 0;
    let mut has_marks = true;
    for book in books {
        // The slot figure is the sum of exactly the same real marks shown on
        // its positions. A single unmarked position makes the whole slot
        // unknown (None), never a partial sum or a zero.
        let mut market_value = Some(0i64);
        let mut sellable_positions = 0;
        for position in &book.positions {
            let last_price_cents = prices
                .get(&position.symbol)
                .copied()
                .filter(|price| *price > 0);
            let market_value_cents =
                last_price_cents.map(|price| position.quantity * price);
            match market_value_cents {
                Some(value) => {
                    if let Some(total) = market_value.as_mut() {
                        *total += value;
                    }
                }
                None => {
                    // A missing real mark makes equity unknown, not zero. It
                    // never allows a fill and never falls back to avg_cost.
                    has_marks = false;
                    market_value = None;
                }
            }
            if position.sellable_quantity > 0 {
                sellable_positions += 1;
            }
            let mut shown = position.clone();
            shown.name = round_names
                .get(&position.symbol)
                .cloned()
                .unwrap_or(None);
            shown.last_price_cents = last_price_cents;
            shown.market_value_cents = market_value_cents;
            positions.push(shown);
        }
        cash_cents += book.cash_cents;
        slots.push(SlotView {
            slot: book.slot,
            cash_cents: book.cash_cents,
            market_value_cents: market_value,
            equity_cents: market_value.map(|value| value + book.cash_cents),
            positions: book.positions.len(),
            sellable_positions,
        });
    }
    let equity_cents = has_marks.then(|| {
        slots
            .iter()
            .filter_map(|slot| slot.equity_cents)
            .sum::<i64>()
    });
    let profit_cents = equity_cents.map(|equity| equity - account.initial_cash_cents);
    AccountView {
        id: account.id.clone(),
        initial_cash_cents: account.initial_cash_cents,
        cash_cents,
        created_at: account.created_at.clone(),
        as_of_round_id: as_of_round_id.map(str::to_string),
        equity_cents,
        profit_cents,
        daily_pnl_cents: None,
        daily_pnl_day: None,
        return_bps: profit_cents.map(|profit| {
            if account.initial_cash_cents > 0 {
                profit * 10_000 / account.initial_cash_cents
            } else {
                0
            }
        }),
        slots,
        positions,
    }
}

/// Use the last committed valuation from an earlier Shanghai session. A
/// ledger with no earlier session starts from its original cash. The caller
/// keeps account, marks, and the equity baseline in the same read snapshot.
fn set_daily_pnl(conn: &impl ConnLike, view: &mut AccountView) -> IntradayResult<()> {
    let mut statement = conn.prepare(
        "SELECT quote_time, equity_cents FROM equity_point ORDER BY rowid DESC",
    )?;
    let mut points = statement.query([])?;
    let Some(latest) = points.next()? else {
        return Ok(());
    };
    let Some(day) = shanghai_quote_day(&latest.get::<_, String>(0)?) else {
        return Ok(());
    };
    view.daily_pnl_day = Some(day.to_string());
    let Some(equity) = view.equity_cents else {
        return Ok(());
    };
    while let Some(point) = points.next()? {
        match shanghai_quote_day(&point.get::<_, String>(0)?) {
            Some(prior_day) if prior_day == day => continue,
            Some(prior_day) if prior_day < day => {
                view.daily_pnl_cents = equity.checked_sub(point.get(1)?);
            }
            _ => {} // A malformed or out-of-order predecessor cannot supply a baseline.
        }
        return Ok(());
    }
    view.daily_pnl_cents = equity.checked_sub(view.initial_cash_cents);
    Ok(())
}

/// The Shanghai session date a caller-supplied timestamp belongs to.
///
/// Every day-based rule (T+1 rollover, archive retention, close review) must
/// agree on this one answer. Truncating the raw string instead splits a single
/// session whenever a caller writes its UTC offset, and makes the day depend on
/// spelling rather than on the market.
/// Whether a caller-supplied timestamp is at or after the 15:00 session close.
///
/// Only a print taken at the close may be republished as that session's daily
/// bar. An 11:30 snapshot is a real price and a real observation, but it is not
/// the close; treating it as one both mis-prices the day and overwrites the
/// exchange's own row under the shared (symbol, day) key.
fn at_or_after_close(stamp: &str) -> bool {
    let shanghai = FixedOffset::east_opt(8 * 3600).expect("+08:00 is a valid offset");
    let local = DateTime::parse_from_rfc3339(stamp)
        .map(|at| at.with_timezone(&shanghai))
        .ok()
        .or_else(|| {
            NaiveDateTime::parse_from_str(stamp, "%Y-%m-%dT%H:%M:%S%.f")
                .or_else(|_| NaiveDateTime::parse_from_str(stamp, "%Y-%m-%d %H:%M:%S%.f"))
                .ok()
                .map(|at| at.and_utc().with_timezone(&shanghai))
        });
    let Some(local) = local else {
        return false; // an undatable round cannot claim to be the close
    };
    local.time() >= chrono::NaiveTime::from_hms_opt(15, 0, 0).expect("15:00 is valid")
}

fn shanghai_round_time(request: &RunRoundRequest) -> Option<NaiveTime> {
    let stamp = &request.quote_time;
    if let Ok(at) = DateTime::parse_from_rfc3339(stamp) {
        return Some(at.with_timezone(&FixedOffset::east_opt(8 * 3600)?).time());
    }
    // Legacy quote times and the live round ID already use Shanghai time.
    ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f"]
        .iter()
        .find_map(|format| NaiveDateTime::parse_from_str(stamp, format).ok())
        .or_else(|| NaiveDateTime::parse_from_str(&request.round_id, "%Y-%m-%d-%H%M%S").ok())
        .map(|at| at.time())
}

fn quote_day(stamp: &str) -> Option<String> {
    shanghai_quote_day(stamp).map(|day| day.format("%Y-%m-%d").to_string())
}

fn shanghai_quote_day(stamp: &str) -> Option<NaiveDate> {
    if let Ok(at) = DateTime::parse_from_rfc3339(stamp) {
        return Some(at.with_timezone(&FixedOffset::east_opt(8 * 3600)?).date_naive());
    }
    // Legacy callers used local timestamp strings. Never truncate an offset
    // string that failed to parse, since it may belong to another session.
    ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f"]
        .iter()
        .find_map(|format| NaiveDateTime::parse_from_str(stamp, format).ok().map(|at| at.date()))
        .or_else(|| NaiveDate::parse_from_str(stamp, "%Y-%m-%d").ok())
}

fn stored_round_execution_tx(
    transaction: &impl ConnLike,
    round_id: &str,
    readback: DecisionReadback,
) -> IntradayResult<Option<RoundExecution>> {
    let Some(mut round) = transaction
        .query_row(
            "SELECT round_id, started_at, finished_at, quote_count, trade_count, ai_ok, \
             ai_error, equity_cents, regime, note FROM round WHERE round_id=?",
            params![round_id],
            map_round,
        )
        .optional()?
    else {
        return Ok(None);
    };
    round.idempotent = false;
    let DecisionReadbackResult {
        decisions,
        decision_count,
        blocked_top3,
    } = decisions_for_response(transaction, round_id, None, readback)?;
    let trades = decorate_trades(transaction, None, read_trades_tx(transaction, round_id)?)?;
    let ai = read_ai_tx(transaction, round_id)?;
    // Replays are pure reads: no quote, decision, trade or equity row is added.
    // The account view is the one committed with this round, so a replay after
    // later rounds still returns the original result byte-for-byte.
    let account_json: String = transaction.query_row(
        "SELECT account_json FROM round WHERE round_id=?",
        params![round_id],
        |row| row.get(0),
    )?;
    let account_view: AccountView = serde_json::from_str(&account_json)?;
    Ok(Some(RoundExecution {
        round,
        decisions,
        decision_count,
        blocked_top3,
        trades,
        account: account_view,
        ai,
    }))
}

fn mark_idempotent(mut outcome: RoundExecution) -> RoundExecution {
    outcome.round.idempotent = true;
    outcome
}

/// Reject blank placeholder names. Rust never invents a name from a symbol.
fn sanitized_name(name: Option<&str>) -> Option<String> {
    let trimmed = name?.trim();
    if trimmed.is_empty() || trimmed == "-" || trimmed == "None" {
        return None;
    }
    Some(trimmed.to_string())
}

/// Resolve display names for read models. The round's own quotes win; otherwise
/// fall back to the most recent non-empty name stored for that symbol. A symbol
/// with no real name anywhere stays NULL, including in an un-migrated old row.
fn resolve_names(
    conn: &impl ConnLike,
    round_id: &str,
    round_names: Option<&BTreeMap<String, Option<String>>>,
    symbols: &BTreeSet<String>,
) -> IntradayResult<BTreeMap<String, Option<String>>> {
    let has_name = conn
        .prepare("PRAGMA table_info(quote_snapshot)")?
        .query_map([], |row| row.get::<_, String>(1))?
        .collect::<Result<Vec<_>, _>>()?
        .iter()
        .any(|column| column == "name");
    let mut out = BTreeMap::new();
    for symbol in symbols {
        // A read-only old database can supply in-flight names from `round_names`
        // but has no stored column to query; no name is fabricated.
        let round_name = round_names
            .and_then(|names| names.get(symbol))
            .and_then(|name| sanitized_name(name.as_deref()));
        if !has_name {
            out.insert(symbol.clone(), round_name);
            continue;
        }
        let round_name = round_name.or_else(|| {
                conn.query_row(
                    "SELECT name FROM quote_snapshot WHERE round_id=? AND symbol=?",
                    params![round_id, symbol],
                    |row| row.get::<_, Option<String>>(0),
                )
                .optional()
                .ok()
                .flatten()
                .and_then(|name| sanitized_name(name.as_deref()))
            });
        let name = round_name.or_else(|| {
            conn.query_row(
                "SELECT name FROM quote_snapshot WHERE symbol=? \
                 AND name IS NOT NULL AND TRIM(name) <> '' AND TRIM(name) <> '-' \
                 AND TRIM(name) <> 'None' ORDER BY rowid DESC LIMIT 1",
                params![symbol],
                |row| row.get::<_, Option<String>>(0),
            )
            .optional()
            .ok()
            .flatten()
            .and_then(|name| sanitized_name(name.as_deref()))
        });
        out.insert(symbol.clone(), name);
    }
    Ok(out)
}

fn decorate_decisions(
    conn: &impl ConnLike,
    round_id: &str,
    round_names: Option<&BTreeMap<String, Option<String>>>,
    mut decisions: Vec<StoredDecision>,
) -> IntradayResult<Vec<StoredDecision>> {
    let symbols: BTreeSet<String> = decisions.iter().map(|item| item.symbol.clone()).collect();
    let names = resolve_names(conn, round_id, round_names, &symbols)?;
    for decision in &mut decisions {
        decision.name = names.get(&decision.symbol).cloned().unwrap_or(None);
        decision.side_label = labels::decision_side_label(&decision.side);
        decision.blocked_label =
            labels::blocked_label(decision.blocked_reason.as_deref());
        decision.slot_label = labels::slot_label(decision.slot.as_str());
    }
    Ok(decisions)
}

fn decorate_trades(
    conn: &impl ConnLike,
    round_names: Option<&BTreeMap<String, Option<String>>>,
    mut trades: Vec<TradeRecord>,
) -> IntradayResult<Vec<TradeRecord>> {
    // A GET may mix many rounds. Name resolution is per trade's own round;
    // group them so an in-flight round's quote names cannot leak across days.
    let mut by_round: BTreeMap<String, Vec<usize>> = BTreeMap::new();
    for (index, trade) in trades.iter().enumerate() {
        by_round
            .entry(trade.round_id.clone())
            .or_default()
            .push(index);
    }
    for (round_id, indices) in by_round {
        let round_symbols: BTreeSet<String> = indices
            .iter()
            .map(|index| trades[*index].symbol.clone())
            .collect();
        let names = resolve_names(conn, &round_id, round_names, &round_symbols)?;
        for index in indices {
            let side = trades[index].side.clone();
            let reason = trades[index].reason.clone();
            trades[index].name = names.get(&trades[index].symbol).cloned().unwrap_or(None);
            trades[index].side_label = labels::trade_side_label(&side);
            trades[index].reason_label = labels::trade_reason_label(&reason);
        }
    }
    Ok(trades)
}

fn read_decisions_tx(
    transaction: &impl ConnLike,
    round_id: &str,
) -> IntradayResult<Vec<StoredDecision>> {
    let mut statement = transaction.prepare(
        "SELECT round_id, slot, symbol, score, threshold, reached_threshold, side, \
         blocked_reason, ai_bias, ai_confidence, ai_applied, factors_json, note, created_at \
         FROM decision WHERE round_id=? ORDER BY symbol, slot",
    )?;
    let rows = statement.query_map(params![round_id], map_decision)?;
    Ok(rows.collect::<Result<Vec<_>, _>>()?)
}

/// What one response may say about the round's decisions.
///
/// The two readback modes fill different halves: a full read carries the rows
/// and derives the count from them, a summary read counts in SQL and carries no
/// rows. Returning a three-tuple made every caller invent a name for a `usize`
/// that means "how many decisions were written", not "how many were returned".
struct DecisionReadbackResult {
    decisions: Vec<StoredDecision>,
    decision_count: usize,
    blocked_top3: Vec<(String, i64)>,
}

fn decisions_for_response(
    conn: &impl ConnLike,
    round_id: &str,
    round_names: Option<&BTreeMap<String, Option<String>>>,
    readback: DecisionReadback,
) -> IntradayResult<DecisionReadbackResult> {
    match readback {
        DecisionReadback::Full => {
            let decisions = decorate_decisions(
                conn,
                round_id,
                round_names,
                read_decisions_tx(conn, round_id)?,
            )?;
            Ok(DecisionReadbackResult {
                decision_count: decisions.len(),
                decisions,
                blocked_top3: Vec::new(),
            })
        }
        DecisionReadback::Summary => {
            let (decision_count, blocked_top3) = read_decision_summary_tx(conn, round_id)?;
            Ok(DecisionReadbackResult {
                decisions: Vec::new(),
                decision_count,
                blocked_top3,
            })
        }
    }
}

fn read_decision_summary_tx(
    conn: &impl ConnLike,
    round_id: &str,
) -> IntradayResult<(usize, Vec<(String, i64)>)> {
    // One scan over the round's index produces every distinct blocked reason.
    // The first key lets equal counts keep the same stable order as a full
    // `ORDER BY symbol, slot` read, while no factor payload is decoded.
    let mut statement = conn.prepare(
        "SELECT blocked_reason, COUNT(*), \
         MIN(symbol || char(31) || slot) \
         FROM decision WHERE round_id=? GROUP BY blocked_reason",
    )?;
    let rows = statement.query_map(params![round_id], |row| {
        Ok((
            row.get::<_, Option<String>>(0)?,
            row.get::<_, i64>(1)?,
            row.get::<_, Option<String>>(2)?,
        ))
    })?;
    let mut total = 0i64;
    let mut blocked: Vec<(String, i64, String)> = Vec::new();
    for row in rows {
        let (reason, count, first) = row?;
        total += count;
        if let Some(reason) = reason {
            blocked.push((reason, count, first.unwrap_or_default()));
        }
    }
    blocked.sort_by(|left, right| {
        right
            .1
            .cmp(&left.1)
            .then_with(|| left.2.cmp(&right.2))
    });
    blocked.truncate(3);
    Ok((
        usize::try_from(total).unwrap_or(usize::MAX),
        blocked
            .into_iter()
            .map(|(reason, count, _)| (reason, count))
            .collect(),
    ))
}

fn read_trades_tx(
    transaction: &impl ConnLike,
    round_id: &str,
) -> IntradayResult<Vec<TradeRecord>> {
    let mut statement = transaction.prepare(
        "SELECT id, round_id, slot, symbol, side, quantity, price_cents, fee_cents, \
         reason, ai_applied, created_at FROM trade WHERE round_id=? ORDER BY id",
    )?;
    let rows = statement.query_map(params![round_id], map_trade)?;
    Ok(rows.collect::<Result<Vec<_>, _>>()?)
}

fn read_ai_tx(
    transaction: &impl ConnLike,
    round_id: &str,
) -> IntradayResult<AiApplication> {
    let application_json: Option<String> = transaction
        .query_row(
            "SELECT application_json FROM ai_observation WHERE round_id=?",
            params![round_id],
            |row| row.get(0),
        )
        .optional()?;
    let Some(application_json) = application_json else {
        return Ok(AiApplication::neutral(round_id, "ai_observation_missing"));
    };
    let mut ai: AiApplication = serde_json::from_str(&application_json)?;
    ai.round_id = round_id.to_string();
    Ok(ai)
}

fn map_decision(row: &rusqlite::Row<'_>) -> Result<StoredDecision, rusqlite::Error> {
    let slot = Slot::parse(&row.get::<_, String>(1)?).unwrap_or(Slot::Steady);
    Ok(StoredDecision {
        round_id: row.get(0)?,
        slot,
        symbol: row.get(2)?,
        name: None,
        side_label: String::new(),
        blocked_label: String::new(),
        slot_label: labels::slot_label(slot.as_str()),
        score: row.get(3)?,
        threshold: row.get(4)?,
        reached_threshold: row.get::<_, i64>(5)? != 0,
        side: row.get(6)?,
        blocked_reason: row.get(7)?,
        ai_bias: row.get(8)?,
        ai_confidence: row.get(9)?,
        ai_applied: row.get::<_, i64>(10)? != 0,
        factors_json: serde_json::from_str(&row.get::<_, String>(11)?)
            .unwrap_or(Value::Null),
        note: row.get(12)?,
        created_at: row.get(13)?,
    })
}

fn map_trade(row: &rusqlite::Row<'_>) -> Result<TradeRecord, rusqlite::Error> {
    let slot = Slot::parse(&row.get::<_, String>(2)?).unwrap_or(Slot::Steady);
    Ok(TradeRecord {
        id: row.get(0)?,
        round_id: row.get(1)?,
        slot,
        symbol: row.get(3)?,
        name: None,
        side_label: String::new(),
        reason_label: String::new(),
        side: row.get(4)?,
        quantity: row.get(5)?,
        price_cents: row.get(6)?,
        fee_cents: row.get(7)?,
        reason: row.get(8)?,
        ai_applied: row.get::<_, i64>(9)? != 0,
        created_at: row.get(10)?,
    })
}

/// A small uniform read surface for `Connection` and `Transaction`.
trait ConnLike {
    fn prepare(&self, sql: &str) -> Result<rusqlite::Statement<'_>, rusqlite::Error>;
    fn query_row<T, F, P>(&self, sql: &str, params: P, f: F) -> Result<T, rusqlite::Error>
    where
        P: rusqlite::Params,
        F: FnOnce(&rusqlite::Row<'_>) -> Result<T, rusqlite::Error>;
    fn execute<P>(&self, sql: &str, params: P) -> Result<usize, rusqlite::Error>
    where
        P: rusqlite::Params;
}

impl ConnLike for Connection {
    fn prepare(&self, sql: &str) -> Result<rusqlite::Statement<'_>, rusqlite::Error> {
        Connection::prepare(self, sql)
    }
    fn query_row<T, F, P>(&self, sql: &str, params: P, f: F) -> Result<T, rusqlite::Error>
    where
        P: rusqlite::Params,
        F: FnOnce(&rusqlite::Row<'_>) -> Result<T, rusqlite::Error>,
    {
        Connection::query_row(self, sql, params, f)
    }
    fn execute<P>(&self, sql: &str, params: P) -> Result<usize, rusqlite::Error>
    where
        P: rusqlite::Params,
    {
        Connection::execute(self, sql, params)
    }
}

impl ConnLike for Transaction<'_> {
    fn prepare(&self, sql: &str) -> Result<rusqlite::Statement<'_>, rusqlite::Error> {
        (**self).prepare(sql)
    }
    fn query_row<T, F, P>(&self, sql: &str, params: P, f: F) -> Result<T, rusqlite::Error>
    where
        P: rusqlite::Params,
        F: FnOnce(&rusqlite::Row<'_>) -> Result<T, rusqlite::Error>,
    {
        (**self).query_row(sql, params, f)
    }
    fn execute<P>(&self, sql: &str, params: P) -> Result<usize, rusqlite::Error>
    where
        P: rusqlite::Params,
    {
        (**self).execute(sql, params)
    }
}

fn map_round(row: &rusqlite::Row<'_>) -> Result<RoundSummary, rusqlite::Error> {
    let ai_ok = row.get::<_, i64>(5)? != 0;
    let ai_error: Option<String> = row.get(6)?;
    let regime: String = row.get(8)?;
    let note: String = row.get(9)?;
    Ok(RoundSummary {
        round_id: row.get(0)?,
        started_at: row.get(1)?,
        finished_at: row.get(2)?,
        quote_count: row.get::<_, i64>(3)? as usize,
        trade_count: row.get::<_, i64>(4)? as usize,
        ai_ok,
        ai_label: labels::ai_label(ai_ok, ai_error.as_deref()),
        ai_error,
        equity_cents: row.get(7)?,
        regime_label: labels::regime_label(&regime),
        regime,
        note_label: labels::note_label(&note),
        note,
        idempotent: false,
    })
}

fn audit_regime(quotes: &[Quote]) -> String {
    let mut advances = 0;
    let mut declines = 0;
    let mut sum = 0i64;
    let mut count = 0i64;
    for quote in quotes {
        if !quote.has_live_price() || quote.prev_close_cents <= 0 {
            continue;
        }
        let change = quote.price_cents - quote.prev_close_cents;
        if change > 0 {
            advances += 1;
        } else if change < 0 {
            declines += 1;
        }
        sum += change * 10_000 / quote.prev_close_cents;
        count += 1;
    }
    if count == 0 {
        return "no_tradable_breadth".into();
    }
    let mean = sum / count;
    if mean > 50 && advances * 2 > count as usize {
        "risk_on".into()
    } else if mean < -50 && declines * 2 > count as usize {
        "risk_off".into()
    } else {
        "mixed".into()
    }
}

pub(crate) fn round_note(
    request: &RunRoundRequest,
    signals: &[DecisionSignal],
    ai: &AiApplication,
) -> String {
    let mut notes = Vec::new();
    let with_history = signals
        .iter()
        .filter(|signal| signal.factors.used_history)
        .count();
    let no_history = signals.len() - with_history;
    // Three mutually exclusive states. The previous wording printed
    // "no_trailing_history_supplied" beside a non-zero explicit count, which
    // reads as a contradiction in the audit trail.
    let total = signals.len();
    if total > 0 && with_history == 0 {
        notes.push(format!("no_trailing_history_supplied; snapshot_only={no_history}"));
    } else if with_history > 0 && no_history > 0 {
        notes.push(format!(
            "partial_trailing_history={with_history}; snapshot_only={no_history}"
        ));
    } else if with_history > 0 {
        notes.push(format!("explicit_trailing_closes={with_history}"));
    }
    notes.push(format!("quotes={}", request.quotes.len()));
    if let Some(error) = &ai.ai_error {
        notes.push(format!("ai_fail_closed={error}"));
    } else if ai.ai_ok() {
        notes.push("ai_applied=1".into());
    }
    if let Some(note) = &request.note {
        notes.push(bounded_text(note, MAX_REASON_CHARS));
    }
    notes.join("; ")
}

fn slot_index(slot: Slot) -> usize {
    match slot {
        Slot::Steady => 0,
        Slot::Aggressive => 1,
    }
}

fn require_bounded<'a>(value: &'a str, name: &str, max: usize) -> IntradayResult<&'a str> {
    if value.trim().is_empty() || value.chars().count() > max {
        return Err(IntradayError::Rules(format!("invalid_{name}")));
    }
    Ok(value)
}

fn bounded_text(value: &str, max: usize) -> String {
    value.chars().take(max).collect()
}
