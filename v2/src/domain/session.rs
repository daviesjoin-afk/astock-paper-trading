//! Whether a symbol could actually have traded in one direction today.
//!
//! A price-limit seal is not a price question: a stock can close at the
//! limit-down price with every bid gone, and no sale executes. Treating the
//! close as a fill silently turns "could not sell" into "sold at the bottom",
//! which both overstates realised losses and understates the positions a book
//! would still be carrying.

/// Which side of the order book was open.
///
/// `sealed_down` blocks sales, `sealed_up` blocks purchases. Both are decided
/// from the session's own high/low against the board's limit, so a stock that
/// merely closed at the limit after trading away from it stays fillable.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Tradeability {
    pub can_buy: bool,
    pub can_sell: bool,
}

impl Tradeability {
    pub const OPEN: Self = Self {
        can_buy: true,
        can_sell: true,
    };
}

/// Daily price limit in basis points for an A-share code.
///
/// 30% Beijing, 20% ChiNext and STAR, 10% main board. Kept next to the
/// tradeability rule so a board's limit and the seal test cannot drift apart.
///
/// The prefix is taken by *characters*, not bytes: `&code[..3]` split a UTF-8
/// continuation byte and panicked the whole round on a symbol like "1代.SH",
/// which is reachable from the round body.
pub fn daily_limit_bps(symbol: &str) -> i64 {
    let code = symbol.split('.').next().unwrap_or("");
    let board = symbol.rsplit('.').next().unwrap_or("");
    let prefix: String = code.chars().take(3).collect();
    match (board, prefix.as_str()) {
        ("BJ", _) => 3_000,
        ("SH", "688") | ("SH", "689") => 2_000,
        ("SZ", "300") | ("SZ", "301") => 2_000,
        _ => 1_000,
    }
}

/// Daily price limit when the instrument's name is known.
///
/// Only a fallback: when the quote carries `limit_up`/`limit_down` those win
/// outright, and they are the authority — the exchanges have changed the ST
/// band over time (main-board ST moved from 5% to 10%), so a rule baked into
/// this function can be stale while a published limit cannot. Measured against
/// the live feed on 2026-11-25: `*ST顾地` (main board) quoted ±10% and
/// `*ST开元` (ChiNext) quoted ±20%, i.e. no 5% band in force.
///
/// The 5% branch is kept for instruments that report an ST name but no limits,
/// where assuming the wider band would report a sealed board as open — the
/// failure that let sells fill into a limit-down with no bids. Erring narrow is
/// the safe direction: it can only refuse a trade, never invent one.
pub fn daily_limit_bps_for(symbol: &str, name: Option<&str>) -> i64 {
    let board_limit = daily_limit_bps(symbol);
    if board_limit != 1_000 {
        return board_limit;
    }
    let Some(name) = name.map(str::trim) else {
        return board_limit;
    };
    // "ST", "*ST", "SST", "S*ST" -- the marker always leads the short name.
    if name.starts_with("ST") || name.starts_with("*ST") || name.starts_with("SST")
        || name.starts_with("S*ST")
    {
        return 500;
    }
    board_limit
}

/// One session's prices, as the seal test needs them.
///
/// The five numbers always travel together and mean nothing apart: a high
/// compared against a different session's low is still "a price", so passing
/// them positionally let a caller mix two sessions without the compiler
/// objecting.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SessionBar {
    /// The exchange's own previous close, which sets today's bands.
    pub prev_close_cents: i64,
    pub open_cents: i64,
    pub high_cents: i64,
    pub low_cents: i64,
    pub close_cents: i64,
}

/// Decide from one session's OHLC whether each side could fill.
///
/// A sealed limit-down session is one where the day never traded above its own
/// low (a single price for the whole session) and that price sits at the
/// limit. The same test mirrored gives a sealed limit-up. `bar.prev_close_cents`
/// must be the exchange's own previous close: without it a 10-for-5 dividend
/// looks like a limit-down and would block every sale for a day.
///
/// Missing or non-positive open/high/low cannot prove a seal, so the session
/// stays open rather than inventing a restriction.
pub fn tradeability(
    symbol: &str,
    name: Option<&str>,
    bar: SessionBar,
    tradable: bool,
) -> Tradeability {
    let SessionBar {
        prev_close_cents,
        open_cents,
        high_cents,
        low_cents,
        close_cents,
    } = bar;
    if !tradable || prev_close_cents <= 0 || open_cents <= 0 || high_cents <= 0 || low_cents <= 0 {
        return Tradeability::OPEN;
    }
    // A-share limits are rounded to the cent, so allow one cent of slack.
    let limit = daily_limit_bps_for(symbol, name);
    let floor = prev_close_cents - (prev_close_cents * limit + 9_999) / 10_000;
    let ceiling = prev_close_cents + (prev_close_cents * limit) / 10_000;
    let single_price = open_cents == high_cents && high_cents == low_cents && low_cents == close_cents;
    if single_price && close_cents <= floor + 1 {
        return Tradeability {
            can_buy: true,
            can_sell: false,
        };
    }
    if single_price && close_cents >= ceiling - 1 {
        return Tradeability {
            can_buy: false,
            can_sell: true,
        };
    }
    Tradeability::OPEN
}
