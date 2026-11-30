use std::collections::BTreeMap;

use super::*;

fn signal(symbol: &str, score: i64) -> (String, SignalScore) {
    (symbol.into(), SignalScore { score, reason: "selection_fixture", short_window: false })
}

fn book() -> SlotBook {
    SlotBook { slot: StrategyId::Steady, cash_cents: 5_000_000,
        positions: vec![], sellable: vec![] }
}

fn prices(symbols: &[&str]) -> BTreeMap<String, i64> {
    symbols.iter().map(|symbol| (symbol.to_string(), 1_000)).collect()
}

#[test]
fn highest_score_wins_the_last_position_regardless_of_stock_code() {
    let mut policy = SlotPolicy::for_strategy(StrategyId::Steady);
    policy.max_positions = 1;
    let closes = prices(&["000001.SZ", "600000.SH"]);
    let orders = orders_for_day_in(StrategyId::Steady,
        &policy,
        SlotState { positions: &[], signals: &[signal("000001.SZ", 45), signal("600000.SH", 90)], sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps::same(&closes));
    assert_eq!(orders.len(), 1);
    assert_eq!(orders[0].symbol, "600000.SH");
}

#[test]
fn equal_scores_use_symbol_ties_and_ignore_input_permutations() {
    let mut policy = SlotPolicy::for_strategy(StrategyId::Steady);
    policy.max_positions = 2;
    let closes = prices(&["000001.SZ", "600000.SH", "300750.SZ"]);
    let signals = vec![signal("600000.SH", 80), signal("300750.SZ", 70),
        signal("000001.SZ", 80)];
    let first = orders_for_day_in(StrategyId::Steady,
        &policy,
        SlotState { positions: &[], signals: &signals, sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps::same(&closes));
    let reverse: Vec<_> = signals.into_iter().rev().collect();
    let second = orders_for_day_in(StrategyId::Steady,
        &policy,
        SlotState { positions: &[], signals: &reverse, sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps::same(&closes));
    assert_eq!(first, second);
    assert_eq!(first.iter().map(|order| order.symbol.as_str()).collect::<Vec<_>>(),
        ["000001.SZ", "600000.SH"]);
}

#[test]
fn an_existing_position_does_not_consume_other_symbols_targets() {
    let policy = SlotPolicy::for_strategy(StrategyId::Steady);
    let mut held = book();
    let fees = fees_cents("buy", 700_000);
    apply_buy(&mut held, "600000.SH", 700, 1_000, fees, "2026-11-10").unwrap();
    let closes = prices(&["600000.SH", "000001.SZ", "300750.SZ", "600001.SH"]);
    let orders = orders_for_day_in(StrategyId::Steady,
        &policy,
        SlotState { positions: &held.positions, signals: &[signal("600000.SH", 100), signal("000001.SZ", 90),
          signal("300750.SZ", 80), signal("600001.SH", 70)], sellable: &held.sellable, cash_cents: held.cash_cents },
        5_000_000, PriceMaps::same(&closes));
    assert_eq!(orders.len(), 2);
    assert_eq!(orders[0].symbol, "000001.SZ");
    assert_eq!(orders[1].symbol, "300750.SZ");
    for order in &orders {
        assert_eq!(order.side, "buy");
        assert_eq!(order.quantity, 700);
        assert!(order.quantity * closes[&order.symbol] <= 750_000);
    }
    assert_eq!(held.positions.len() + orders.len(), policy.max_positions);
}

#[test]
fn halted_holdings_still_occupy_the_total_budget_and_a_position() {
    let policy = SlotPolicy::for_strategy(StrategyId::Steady);
    let mut held = book();
    apply_buy(&mut held, "600000.SH", 1_000, 4_000,
        fees_cents("buy", 4_000_000), "2026-11-10").unwrap();
    let closes = prices(&["000001.SZ", "300750.SZ"]);
    let mut valuations = closes.clone();
    valuations.insert("600000.SH".into(), 4_000);
    let orders = orders_for_day_in(StrategyId::Steady,
        &policy,
        SlotState { positions: &held.positions, signals: &[signal("000001.SZ", 90), signal("300750.SZ", 80),
          signal("600000.SH", -100)], sellable: &held.sellable, cash_cents: held.cash_cents },
        5_000_000, PriceMaps { fill: &closes, trigger: &closes, valuation: &valuations });
    assert_eq!(orders.len(), 1);
    assert_eq!((orders[0].symbol.as_str(), orders[0].side.as_str(), orders[0].quantity),
        ("000001.SZ", "buy", 400));
    let amount = orders[0].quantity * closes[&orders[0].symbol];
    let cost = amount + fees_cents("buy", amount);
    assert!(held.cash_cents - cost >= 500_000);
    assert!(4_000_000 + amount <= 5_000_000 - 500_000);
}

#[test]
fn pending_buys_respect_actual_cash_commission_floor_and_whole_lots() {
    let policy = SlotPolicy::for_strategy(StrategyId::Steady);
    let closes = prices(&["000001.SZ", "600000.SH", "300750.SZ"]);
    let orders = orders_for_day_in(StrategyId::Steady,
        &policy,
        SlotState { positions: &[], signals: &[signal("000001.SZ", 90), signal("600000.SH", 80), signal("300750.SZ", 70)], sellable: &[], cash_cents: 850_000 },
        5_000_000, PriceMaps::same(&closes));
    assert_eq!(orders.len(), 1);
    assert_eq!(orders[0].quantity, 300);
    let total_cost: i64 = orders.iter().map(|order| {
        let amount = order.quantity * closes[&order.symbol];
        assert_eq!(order.quantity % 100, 0);
        assert!(amount <= 750_000);
        amount + fees_cents("buy", amount)
    }).sum();
    assert!(850_000 - total_cost >= 500_000);
}

#[test]
fn a_next_session_stop_triggers_on_the_prior_close_not_the_fill_price() {
    // Position cost 1,000. Yesterday closed at 880 (a 12% break of the steady
    // stop), but today gaps back to 1,000. A same-close book sees no stop and
    // holds; a next-session book must exit on the evidence it had.
    let mut book = book();
    book.cash_cents = 20_000_000;
    apply_buy(&mut book, "600000.SH", 1_000, 10_000,
        fees_cents("buy", 10_000_000), "2026-11-10").unwrap();
    settle_overnight(&mut book).unwrap();
    let policy = {
        let mut policy = SlotPolicy::for_strategy(StrategyId::Steady);
        policy.max_positions = 3;
        policy
    };
    let fill = BTreeMap::from([("600000.SH".to_string(), 10_000)]);
    let trigger = BTreeMap::from([("600000.SH".to_string(), 8_800)]);
    let signals = [signal("600000.SH", 0)];

    let same_close = orders_for_day_in_split(StrategyId::Steady,
        &policy,
        SlotState { positions: &book.positions, signals: &signals, sellable: &book.sellable, cash_cents: book.cash_cents },
        5_000_000, PriceMaps::same(&fill));
    assert!(same_close.is_empty(), "the same-close book sees no loss: {same_close:?}");

    let next_session = orders_for_day_in_split(StrategyId::Steady,
        &policy,
        SlotState { positions: &book.positions, signals: &signals, sellable: &book.sellable, cash_cents: book.cash_cents },
        5_000_000, PriceMaps { fill: &fill, trigger: &trigger, valuation: &fill });
    assert_eq!(next_session.len(), 1);
    assert_eq!((next_session[0].side.as_str(), next_session[0].quantity), ("sell", 1_000));
}

#[test]
fn a_next_session_buy_is_priced_by_the_fill_map_not_the_decision_map() {
    // The decision map stands in for what the strategy already knew; the fill
    // map is the only price that may enter a quantity or a recorded trade.
    let policy = SlotPolicy::for_strategy(StrategyId::Steady);
    let decision = BTreeMap::from([("600000.SH".to_string(), 500)]);
    let fill = BTreeMap::from([("600000.SH".to_string(), 1_000)]);
    let orders = orders_for_day_in_split(StrategyId::Steady,
        &policy,
        SlotState { positions: &[], signals: &[signal("600000.SH", 90)], sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps { fill: &fill, trigger: &decision, valuation: &fill });
    assert_eq!(orders.len(), 1);
    assert_eq!(orders[0].quantity, 700, "sized at the fill price, not the stale one");
    assert_eq!(orders[0].quantity * fill["600000.SH"], 700_000);

    // A name with no tradable close today cannot be filled, whatever the
    // decision map says about yesterday.
    let blocked = orders_for_day_in_split(StrategyId::Steady,
        &policy,
        SlotState { positions: &[], signals: &[signal("600000.SH", 90)], sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps { fill: &BTreeMap::new(), trigger: &decision, valuation: &BTreeMap::new() });
    assert!(blocked.is_empty(), "a halt must not be filled at a stale price");
}

#[test]
fn a_repeated_symbol_cannot_take_two_per_symbol_slots() {
    let mut policy = SlotPolicy::for_strategy(StrategyId::Steady);
    policy.max_positions = 3;
    let closes = prices(&["000001.SZ", "600000.SH"]);
    let orders = orders_for_day_in(StrategyId::Steady,
        &policy,
        SlotState { positions: &[], signals: &[signal("000001.SZ", 90), signal("000001.SZ", 90), signal("600000.SH", 80)], sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps::same(&closes));
    assert_eq!(orders.iter().filter(|order| order.symbol == "000001.SZ").count(), 1);
    assert_eq!(orders.len(), 2);
    let per_symbol: i64 = orders.iter().filter(|order| order.symbol == "000001.SZ")
        .map(|order| order.quantity * closes[&order.symbol]).sum();
    assert!(per_symbol <= 750_000, "one name exceeded its own cap: {per_symbol}");
}

#[test]
fn exits_do_not_pre_spend_sale_proceeds_or_free_a_position_early() {
    let mut policy = SlotPolicy::for_strategy(StrategyId::Steady);
    policy.max_positions = 1;
    let mut held = book();
    apply_buy(&mut held, "600000.SH", 700, 1_000,
        fees_cents("buy", 700_000), "2026-11-10").unwrap();
    settle_overnight(&mut held).unwrap();
    let closes = prices(&["600000.SH", "000001.SZ"]);
    // Independently exercise a full position limit with cash, and spare
    // position capacity with cash already at the floor. Neither may use the
    // pending sale to open the candidate before that sale has executed.
    for (max_positions, cash) in [(1, held.cash_cents), (3, 500_000)] {
        policy.max_positions = max_positions;
        let orders = orders_for_day_in(StrategyId::Steady,
        &policy,
        SlotState { positions: &held.positions, signals: &[signal("000001.SZ", 90), signal("600000.SH", -100)], sellable: &held.sellable, cash_cents: cash },
        5_000_000, PriceMaps::same(&closes));
        assert_eq!(orders.len(), 1, "position limit {max_positions}, cash {cash}");
        assert_eq!(orders[0].side, "sell");
        assert_eq!(orders[0].symbol, "600000.SH");
    }
}

#[test]
fn a_stronger_score_gets_a_larger_share_of_its_target() {
    // Measured: aggressive entries scoring >=96 averaged +153 bps, those under
    // 90 averaged -103. A flat target sizes both the same, so the spread never
    // reaches the account.
    let mut policy = SlotPolicy::for_strategy(StrategyId::Aggressive);
    policy.max_positions = 3;
    policy.target_weight_bps = 1_500;
    policy.score_tiers = vec![(96, 20_000), (0, 10_000)];
    let closes = prices(&["600000.SH"]);

    let strong = orders_for_day_in(StrategyId::Aggressive,
        &policy,
        SlotState { positions: &[], signals: &[signal("600000.SH", 98)], sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps::same(&closes));
    let weak = orders_for_day_in(StrategyId::Aggressive,
        &policy,
        SlotState { positions: &[], signals: &[signal("600000.SH", 70)], sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps::same(&closes));
    // Whole lots at a 1000 price, with commission: the top tier's 1,500,000
    // fills exactly, while the base tier's 750,000 steps down to 700 shares.
    assert_eq!(strong[0].quantity * closes["600000.SH"], 1_500_000,
               "the top tier doubles the target");
    assert_eq!(weak[0].quantity * closes["600000.SH"], 700_000,
               "the base tier uses the plain target");
}

#[test]
fn an_empty_tier_list_keeps_every_entry_at_the_full_target() {
    // The steady slot carries no tiers; its sizing must not change.
    let mut policy = SlotPolicy::for_strategy(StrategyId::Steady);
    policy.max_positions = 3;
    policy.score_tiers = Vec::new();
    let closes = prices(&["600000.SH"]);
    let orders = orders_for_day_in(StrategyId::Steady,
        &policy,
        SlotState { positions: &[], signals: &[signal("600000.SH", 60)], sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps::same(&closes));
    assert_eq!(orders[0].quantity * closes["600000.SH"], 700_000);
}

#[test]
fn the_highest_matching_tier_wins() {
    // Tiers are declared highest-first; a score clearing several takes the first.
    let mut policy = SlotPolicy::for_strategy(StrategyId::Aggressive);
    policy.max_positions = 3;
    policy.target_weight_bps = 1_000;
    policy.score_tiers = vec![(96, 30_000), (90, 20_000), (0, 10_000)];
    let closes = prices(&["600000.SH"]);
    let orders = orders_for_day_in(StrategyId::Aggressive,
        &policy,
        SlotState { positions: &[], signals: &[signal("600000.SH", 97)], sellable: &[], cash_cents: 5_000_000 },
        5_000_000, PriceMaps::same(&closes));
    assert_eq!(orders[0].quantity * closes["600000.SH"], 1_500_000);
}
